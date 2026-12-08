#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_server.py —— 把 oc-gov 打成「服务端部署包」（Linux tar.gz + Windows zip）。

和 `tools/build_release.py` 的分工：

    build_release.py  → 桌面交付：解压双击 run.cmd，Windows 单机自用
    build_server.py   → 服务器部署：systemd / 计划任务 + Nginx 反代 + HTTPS

两者共用的判断只有一条：**本机私有状态一律不进包**。这里额外做了三件事：

  1. 知识库随包走（data/law.json、law_src、doc_src、rag.json、rag_files、rag_idx），
     但落到包里的 `seed/` 而不是 `data/` —— 安装脚本再铺进 `data/`。这样升级覆盖
     代码时不会顺手把运维的业务数据盖回出厂状态。
  2. 排除 config/local.env、notify.json、wemeet.json（key / webhook / 授权码）。
  3. 打包完真的跑一遍：解压 → 铺种子 → 起服务 → 探 /api/health 与 /api/rag/bases。
     知识库索引跨机器能不能读，只有跑一次才知道。

用法：
    python tools/build_server.py                 # 打包 + 验证
    python tools/build_server.py --no-verify     # 只打包
    python tools/build_server.py --out D:\\dist   # 输出目录
    python tools/build_server.py --force         # 跳过敏感内容阻断（慎用）
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "tools"

# ---------------------------------------------------------------- 收什么

INCLUDE_DIRS = ["app", "core", "experts", "plugins"]

INCLUDE_ROOT_FILES = [
    "README.md",
    "LICENSE",
    "requirements-optional.txt",
    "run.cmd",          # 手工排查用（双击起服务 + 开浏览器）；服务形态用 deploy/windows
]

INCLUDE_CONFIG = [
    "govdata.json",
    "local.env.example",
    "notify.example.json",
    "wemeet.example.json",
]

# docs 只挑与部署/设计有关的那几份；分镜图、字幕稿、生成的 workbench.html 不带
INCLUDE_DOCS = [
    "permission-design.md",
    "数据接入方案.md",
    "upstream-notes.md",
    "tencent-meeting-integration.md",
    "lawbook-plan.md",
    "coherent-questions.md",
]

INCLUDE_TOOLS = ["law_import.py", "doc_import.py", "rag_reembed.py"]

# 知识库：从 data/ 搬进 seed/
SEED_ITEMS = [
    "law.json",
    "law_src",
    "doc_src",
    "rag.json",
    "rag_files",
    "rag_idx",
]

# deploy/ 整个目录照搬（安装脚本、systemd、nginx 配置、DEPLOY.md）
DEPLOY_DIR = "deploy"

SKIP_DIRS = {
    ".git", ".venv", "__pycache__", ".workbuddy", ".pytest_cache", ".mypy_cache",
    ".idea", ".vscode", "dist", "data", "seed", "node_modules",
}
SKIP_SUFFIX = {".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp"}
SKIP_NAMES = {".DS_Store", "Thumbs.db", "credentials.json", "sessions.json",
              "audit.jsonl", "models.json", "chats.json"}

# ---------------------------------------------------------------- 敏感内容

SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{20,}"), "疑似 OpenAI 风格 API key"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "疑似 GitHub token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "疑似 AWS Access Key"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"), "疑似 Slack token"),
    (re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"), "私钥"),
]
ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret|token|passwd|password|authorization)\b\s*[:=]\s*"
    r"[\"']?([A-Za-z0-9_\-\.]{16,})"
)
PLACEHOLDER_HINTS = ("your", "xxx", "example", "placeholder", "change", "todo",
                     "redacted", "dummy", "here", "test", "local")

TEXT_SUFFIXES = {
    ".py", ".md", ".json", ".yaml", ".yml", ".txt", ".html", ".htm", ".js",
    ".css", ".cmd", ".bat", ".ps1", ".sh", ".service", ".conf", ".example", ".env",
}


def ok(msg: str) -> None:
    print(f"      {msg}")


def collect_files() -> list[Path]:
    """返回要打包的文件，相对仓库根。"""
    keep: list[Path] = []

    def add_file(p: Path) -> None:
        rel = p.relative_to(ROOT)
        if rel.suffix.lower() in SKIP_SUFFIX or rel.name in SKIP_NAMES:
            return
        keep.append(rel)

    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(x for x in dirnames if x not in SKIP_DIRS)
            for fn in sorted(filenames):
                add_file(Path(dirpath) / fn)

    for fn in INCLUDE_ROOT_FILES:
        p = ROOT / fn
        if p.is_file():
            add_file(p)

    for fn in INCLUDE_CONFIG:
        p = ROOT / "config" / fn
        if p.is_file():
            add_file(p)

    for fn in INCLUDE_DOCS:
        p = ROOT / "docs" / fn
        if p.is_file():
            add_file(p)

    for fn in INCLUDE_TOOLS:
        p = HERE / fn
        if p.is_file():
            add_file(p)

    # deploy/ 整目录（安装脚本本身要进包）
    deploy = ROOT / DEPLOY_DIR
    if deploy.is_dir():
        for dirpath, dirnames, filenames in os.walk(deploy):
            dirnames[:] = sorted(x for x in dirnames if x not in SKIP_DIRS)
            for fn in sorted(filenames):
                add_file(Path(dirpath) / fn)

    return keep


def collect_seed() -> tuple[list[Path], list[str]]:
    """知识库素材，相对 data/。返回 (存在的文件, 缺失项)。"""
    files: list[Path] = []
    missing: list[str] = []
    for item in SEED_ITEMS:
        p = ROOT / "data" / item
        if not p.exists():
            missing.append(item)
            continue
        if p.is_file():
            files.append(Path(item))
        else:
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = sorted(x for x in dirnames if x not in SKIP_DIRS)
                for fn in sorted(filenames):
                    if fn in SKIP_NAMES or Path(fn).suffix.lower() in SKIP_SUFFIX:
                        continue
                    files.append((Path(dirpath) / fn).relative_to(ROOT / "data"))
    return files, missing


def scan_secrets(scan_root: Path) -> tuple[list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []
    for p in sorted(scan_root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = p.relative_to(scan_root)
        for pat, label in SECRET_PATTERNS:
            for m in pat.finditer(text):
                blockers.append(f"{rel}: {label} -> {m.group(0)[:20]}...")
        for m in ASSIGN_RE.finditer(text):
            value = m.group(2)
            low = value.lower()
            if any(h in low for h in PLACEHOLDER_HINTS):
                continue
            if low in {"localhost", "127.0.0.1", "bearer"}:
                continue
            blockers.append(f"{rel}: 疑似硬编码凭证 {m.group(1)}={value[:6]}...")
        # 构建机的路径痕迹：会误导运维按错路径操作
        for m in re.finditer(r"[A-Za-z]:[\\/](?:[^\s\"'<>|]{2,40})", text):
            token = m.group(0)
            if token.startswith(("E:\\octop", "E:/octop", "D:\\溧阳", "C:\\Users")):
                warnings.append(f"{rel}: 本机路径 {token}")
    return blockers, warnings


# ---------------------------------------------------------------- 归档

def stage(keep: list[Path], seed: list[Path], pkg_root: Path) -> None:
    for rel in keep:
        dst = pkg_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)

    for rel in seed:
        dst = pkg_root / "seed" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "data" / rel, dst)

    # 部署说明放包根：运维第一眼要看的东西不该藏在 deploy/ 里
    deploy_doc = pkg_root / "deploy" / "DEPLOY.md"
    if deploy_doc.is_file():
        shutil.move(str(deploy_doc), str(pkg_root / "DEPLOY.md"))

    (pkg_root / "START-HERE.txt").write_text(
        "oc-gov 服务端部署包\n"
        "==================\n\n"
        "先读 DEPLOY.md（中文，含 Linux / Windows 两条安装路径与 Nginx 配置）。\n\n"
        "Linux:\n"
        "    tar xzf oc-gov-server-*.tar.gz && cd oc-gov-server-*\n"
        "    sudo bash deploy/linux/install.sh\n\n"
        "Windows（管理员 PowerShell）:\n"
        "    解压 zip，进入目录，执行\n"
        "    powershell -ExecutionPolicy Bypass -File deploy\\windows\\install.ps1\n\n"
        "包内不含业务数据、登录口令、API key —— 首次启动时在本机生成。\n"
        "装完请立刻记下日志里打印的登录口令，它只打印一次。\n",
        encoding="utf-8",
    )

    # 脚本的换行与编码：这几类文件错一个字节在对方机器上就跑不起来。
    #   .sh  必须 LF + 无 BOM，否则 bash 报 "bad interpreter" 或不认 shebang
    #   .cmd 必须 CRLF —— LF-only 的批处理会被 cmd.exe 吞掉行首字符（见 .gitattributes）
    #   .ps1 必须 CRLF + UTF-8 BOM —— PowerShell 5.1 按 ANSI 读无 BOM 文件，中文会破坏语法
    for p in pkg_root.rglob("*"):
        if not p.is_file():
            continue
        suffix = p.suffix.lower()
        if suffix not in {".sh", ".cmd", ".bat", ".ps1"}:
            continue

        raw = p.read_bytes().replace(b"\r\n", b"\n")

        if suffix == ".sh":
            if not raw.startswith(b"#!"):
                raise RuntimeError(f"{p} 缺 shebang")
            p.write_bytes(raw)
            continue

        if suffix in {".cmd", ".bat"}:
            try:
                raw.decode("ascii")
            except UnicodeDecodeError:
                raise RuntimeError(f"{p.name} 含非 ASCII 字符，cmd.exe 下会乱码") from None

        crlf = raw.replace(b"\n", b"\r\n")
        if suffix == ".ps1" and not crlf.startswith(b"\xef\xbb\xbf"):
            crlf = b"\xef\xbb\xbf" + crlf
        p.write_bytes(crlf)


def make_tar(src_dir: Path, out: Path, arc_root: str) -> None:
    with tarfile.open(out, "w:gz", compresslevel=9) as tar:
        for p in sorted(src_dir.rglob("*")):
            arc = f"{arc_root}/{p.relative_to(src_dir).as_posix()}"
            info = tar.gettarinfo(str(p), arcname=arc)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mode = 0o755 if p.suffix == ".sh" else (0o755 if p.is_dir() else 0o644)
            if p.is_file():
                with p.open("rb") as fh:
                    tar.addfile(info, fh)
            else:
                tar.addfile(info)


def make_zip(src_dir: Path, out: Path, arc_root: str) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(src_dir.rglob("*")):
            arc = f"{arc_root}/{p.relative_to(src_dir).as_posix()}"
            if p.is_dir():
                zi = zipfile.ZipInfo(arc + "/")
                zi.external_attr = (0o40755 << 16) | 0x10
                z.writestr(zi, b"")
            else:
                zi = zipfile.ZipInfo.from_file(p, arc)
                zi.external_attr = (0o100755 if p.suffix == ".sh" else 0o100644) << 16
                zi.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(zi, p.read_bytes())


# ---------------------------------------------------------------- 验证

def free_port() -> int:
    for port in range(18390, 18490):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("找不到空闲端口")


def _get(url: str, timeout: float = 3.0) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception:
        return 0, b""


def verify(tar_path: Path) -> tuple[bool, list[str]]:
    """解压 → 铺种子 → 起服务 → 探健康检查与知识库。"""
    logs: list[str] = []
    tmp = Path(tempfile.mkdtemp(prefix="ocgov-srv-"))
    proc = None
    try:
        with tarfile.open(tar_path) as tar:
            try:
                tar.extractall(tmp, filter="data")   # 3.12+ 默认策略，显式写死免得版本差异
            except TypeError:
                tar.extractall(tmp)
        tops = [p for p in tmp.iterdir() if p.is_dir()]
        if len(tops) != 1:
            return False, [f"顶层目录异常：{[p.name for p in tops]}"]
        pkg = tops[0]
        logs.append(f"解压到 {pkg.name}/")

        for bad in ("data", "seed/../data", "config/local.env", ".venv",
                    "run-llm.cmd", "start-all.ps1"):
            if (pkg / bad).exists():
                return False, logs + [f"包里混进了不该有的东西：{bad}"]

        seed = subprocess.run(
            [sys.executable, str(pkg / "deploy" / "seed_kb.py"),
             "--src", str(pkg / "seed"), "--dst", str(pkg / "data")],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
        )
        logs.append(seed.stdout.strip() or f"seed_kb 退出码 {seed.returncode}")
        if seed.returncode != 0 or not (pkg / "data" / "rag.json").exists():
            return False, logs + ["知识库没铺进去", seed.stderr[-400:]]

        port = free_port()
        env = dict(os.environ)
        env.update({
            "OCGOV_HOST": "127.0.0.1",
            "OCGOV_PORT": str(port),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        })
        env.pop("OCGOV_DATA", None)   # 验证的是「数据就在程序目录」，不测搬迁
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(pkg / "app" / "main.py"), str(port)],
            cwd=str(pkg), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="ignore",
        )

        base = f"http://127.0.0.1:{port}"
        ready = False
        for _ in range(40):
            code, body = _get(f"{base}/api/health")
            if code == 200:
                ready = True
                break
            time.sleep(0.6)

        if not ready:
            try:
                out = proc.communicate(timeout=3)[0] or ""
            except subprocess.TimeoutExpired:
                proc.kill()
                out = ""
            tail = "\n".join(out.strip().splitlines()[-25:])
            return False, logs + ["服务没起来，输出末尾：", tail]

        code, body = _get(f"{base}/")
        logs.append(f"首页：HTTP {code}，{len(body)} 字节")
        if code != 200 or len(body) < 500:
            return False, logs + ["首页不可用"]

        code, body = _get(f"{base}/api/rag/bases")
        try:
            import json
            data = json.loads(body.decode("utf-8", "ignore"))
            bases = data.get("bases") or []
            stats = data.get("stats") or {}
            logs.append(f"知识库：{len(bases)} 个库，{stats.get('documents', '?')} 份文档，"
                        f"{stats.get('chunks', '?')} 个切块")
            if not bases:
                return False, logs + ["知识库为空 —— 种子没生效"]
        except Exception as exc:
            return False, logs + [f"/api/rag/bases 解析失败：{exc!r}"]

        # 真搜一次：向量索引跨机器能不能读，只有搜过才知道
        code, body = _get(f"{base}/api/rag?q=%E7%94%9F%E6%80%81%E7%8E%AF%E5%A2%83&k=3")
        try:
            import json
            hits = json.loads(body.decode("utf-8", "ignore")).get("hits") or []
            logs.append(f"检索「生态环境」命中 {len(hits)} 条")
            if not hits:
                logs.append("（检索无命中，索引可能需要重建，但不影响启动）")
        except Exception:
            logs.append("检索接口未返回预期结构（不阻断验证）")

        gen = sorted(p.name for p in (pkg / "data").glob("*.json"))
        logs.append(f"数据目录：{len(gen)} 个 JSON（含业务与运行时状态）")
        if "credentials.json" not in gen:
            return False, logs + ["首次启动没生成 credentials.json，鉴权链路可能有问题"]

        return True, logs
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="打包 oc-gov 服务端部署包")
    ap.add_argument("--out", default=r"E:\octop-dashan\dist\server", help="输出目录")
    ap.add_argument("--no-verify", action="store_true", help="跳过解压启动验证")
    ap.add_argument("--force", action="store_true", help="跳过敏感内容阻断")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print("  oc-gov 服务端部署包")
    print("=" * 70)

    keep = collect_files()
    seed, missing = collect_seed()
    print(f"\n[1/5] 收集：代码 {len(keep)} 个文件，知识库 {len(seed)} 个文件")
    if missing:
        print(f"      [!] data/ 里缺这些（不影响打包，但知识库会不全）：{', '.join(missing)}")

    today = dt.date.today().strftime("%Y%m%d")
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        commit = ""
    name = f"oc-gov-server-{today}" + (f"-{commit}" if commit else "")

    staging = out_dir / "_staging"
    if staging.exists():
        shutil.rmtree(staging)
    pkg_root = staging / name

    print(f"\n[2/5] 暂存到 {pkg_root.name} ...")
    stage(keep, seed, pkg_root)

    print("\n[3/5] 敏感内容扫描 ...")
    blockers, warnings = scan_secrets(pkg_root)
    if warnings:
        uniq = sorted(set(warnings))
        print(f"      提示：{len(uniq)} 处构建机路径痕迹（不阻断，但会在文档里露出本机路径）")
        for w in uniq[:3]:
            print(f"        · {w}")
    if blockers:
        uniq = sorted(set(blockers))
        print(f"      [!] 发现 {len(uniq)} 处疑似凭证：")
        for b in uniq[:10]:
            print(f"        · {b}")
        if not args.force:
            print("\n      已中止，产物未生成。核对后确认是误报再加 --force。")
            return 2
        print("      --force 已指定，继续。")
    else:
        print("      未发现明文凭证。")

    tar_path = out_dir / f"{name}.tar.gz"
    zip_path = out_dir / f"{name}.zip"
    for p in (tar_path, zip_path):
        if p.exists():
            p.unlink()

    print("\n[4/5] 生成归档 ...")
    make_tar(pkg_root, tar_path, name)
    make_zip(pkg_root, zip_path, name)
    raw = sum(p.stat().st_size for p in pkg_root.rglob("*") if p.is_file())
    for p in (tar_path, zip_path):
        print(f"      {p.name:<44} {p.stat().st_size/1024/1024:6.2f} MB")
    print(f"      {'原始大小':<40} {raw/1024/1024:6.2f} MB")

    if args.no_verify:
        print("\n[5/5] 已跳过验证（--no-verify）")
        return 0

    print("\n[5/5] 解压试跑（铺种子 → 起服务 → 查健康与知识库）...")
    good, logs = verify(tar_path)
    for line in logs:
        for i, sub in enumerate(str(line).splitlines()):
            print(("      " if i == 0 else "        ") + sub)

    if not good:
        print("\n      [!] 验证失败，这个包不要发出去。")
        return 1

    shutil.rmtree(staging, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"  完成：{name}")
    print(f"  Linux   {tar_path.name}  →  sudo bash deploy/linux/install.sh")
    print(f"  Windows {zip_path.name}  →  install.ps1（管理员 PowerShell）")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
