import argparse
import datetime as dt
import gzip
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

# -----------------------------
# Logger
# -----------------------------
class Logger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8", errors="replace")
    def log(self, msg: str):
        line = f"[{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        print(line)
        try:
            self._fh.write(line + "\n"); self._fh.flush()
        except Exception:
            pass
    def close(self):
        try:
            self._fh.close()
        except Exception:
            pass

# -----------------------------
# System resources
# -----------------------------
def total_ram_bytes() -> Optional[int]:
    try:
        import psutil  # type: ignore
        return int(psutil.virtual_memory().total)
    except Exception:
        pass
    try:
        if platform.system().lower() == "darwin":
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()
            return int(out)
    except Exception:
        pass
    try:
        if platform.system().lower() == "linux":
            with open("/proc/meminfo", "r") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) * 1024
    except Exception:
        pass
    return None

def auto_xmx() -> Optional[str]:
    total = total_ram_bytes()
    if not total or total < 512 * 1024 * 1024:
        return None
    return f"-Xmx{max(1, int(total * 0.80) // (1024 ** 3))}g"

def cpu_threads_auto() -> int:
    return max(1, os.cpu_count() or 1)

# -----------------------------
# Shell helpers
# -----------------------------
def run(cmd: List[str], logger: Logger,
        timeout: Optional[int] = None,
        cwd: Optional[Path] = None,
        env: Optional[dict] = None) -> Tuple[int, str, str]:
    logger.log("$ " + " ".join(cmd))
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, cwd=str(cwd) if cwd else None, env=env)
        out, err = p.communicate(timeout=timeout)
        if out: logger.log("[stdout]\n" + out.strip())
        if err: logger.log("[stderr]\n" + err.strip())
        return p.returncode, out or "", err or ""
    except FileNotFoundError as e:
        logger.log(f"[error] {e}")
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        try:
            p.kill(); out, err = p.communicate()
        except Exception:
            out, err = "", ""
        logger.log("[timeout] process killed")
        return -1, out or "", err or "[timeout]"
    except Exception as e:
        logger.log(f"[error] {e}")
        return 1, "", str(e)

# -----------------------------
# Tool discovery
# -----------------------------
def which_java(java_bin: Optional[str]) -> Optional[str]:
    if java_bin:
        return java_bin
    jh = os.environ.get("JAVA_HOME")
    if jh:
        cand = Path(jh) / "bin" / "java"
        if cand.exists(): return str(cand)
    return shutil.which("java")

def pick_existing(paths: List[Path]) -> Optional[Path]:
    for p in paths:
        if p and p.exists():
            return p
    return None

def detect_tools(apktool_arg: Optional[str], jadx_arg: Optional[str], base_dir: Path) -> Tuple[Optional[Path], Optional[Path]]:
    # Try explicit args, then common filenames in current dir
    apktool = pick_existing([
        Path(apktool_arg).resolve() if apktool_arg else None,
        base_dir / "apktool.jar",
    ])
    # accept both names for jadx
    jadx = pick_existing([
        Path(jadx_arg).resolve() if jadx_arg else None,
        base_dir / "jadx.jar",
        base_dir / "jadx-cli.jar",
    ])
    return apktool, jadx

def tool_versions(java_bin: str, apktool: Optional[Path], jadx: Optional[Path], xmx: Optional[str], logger: Logger):
    try:
        jv = subprocess.check_output([java_bin, "-version"], stderr=subprocess.STDOUT, text=True).strip().splitlines()[0]
    except Exception:
        jv = "unknown"
    if apktool:
        run([java_bin] + ([xmx] if xmx else []) + ["-jar", str(apktool), "version"], logger)
    if jadx:
        run([java_bin] + ([xmx] if xmx else []) + ["-jar", str(jadx), "--version"], logger)
    return jv

# -----------------------------
# Decompile steps
# -----------------------------
def apktool_decode(java_bin: str, apktool_jar: Path, apk: Path, out_dir: Path, xmx: Optional[str], logger: Logger):
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [java_bin] + ([xmx] if xmx else []) + ["-jar", str(apktool_jar), "d", "-f", "-o", str(out_dir), str(apk)]
    run(cmd, logger)

def try_jadx(java_bin: str, jadx_jar: Path, args: List[str], logger: Logger) -> int:
    code, _, _ = run([java_bin, "-jar", str(jadx_jar)] + args, logger)
    return code

def jadx_decompile(java_bin: str, jadx_jar: Path, apk: Path, out_dir: Path, threads: int,
                   xmx: Optional[str], classpath_jars: List[Path], logger: Logger):
    out_dir.mkdir(parents=True, exist_ok=True)
    base = [java_bin] + ([xmx] if xmx else []) + ["-jar", str(jadx_jar)]
    common = ["-j", str(threads), "--deobf", "-d", str(out_dir), str(apk)]
    if classpath_jars:
        cp_str = os.pathsep.join(str(p) for p in classpath_jars)
        # Try '--class-path' first, then fallback to '-cp' if needed
        code, _, err = run(base + ["--class-path", cp_str] + common, logger)
        if code != 0 and "Unknown option" in err:
            run(base + ["-cp", cp_str] + common, logger)
    else:
        run(base + common, logger)

# -----------------------------
# File utilities & diff
# -----------------------------
JADX_SKIP_PREFIXES = (
    "/* JADX WARN:",
    "/* JADX ERROR:",
    "/* renamed from:",
    "/* loaded from:",
)
def clean_noise(text: str, rel: str) -> str:
    # Only for likely source files
    if not (rel.endswith(".java") or rel.endswith(".kt") or rel.endswith(".smali")):
        return text
    keep = []
    for ln in text.splitlines():
        s = ln.lstrip()
        if any(s.startswith(p) for p in JADX_SKIP_PREFIXES):
            continue
        keep.append(ln)
    return "\n".join(keep)

def read_text(path: Path, encoding="utf-8") -> str:
    try:
        with open(path, "r", encoding=encoding, errors="replace") as fh:
            return fh.read()
    except Exception:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            return data.decode(encoding, errors="replace")
        except Exception:
            return ""

def list_files(root: Path) -> List[Path]:
    out: List[Path] = []
    for d, _, fns in os.walk(root):
        for f in fns:
            out.append(Path(d) / f)
    return out

def build_namespace_map(
    apktool_root: Path, jadx_root: Path
) -> dict:
    """
    Returns mapping of namespaced relative paths -> absolute file path.
    e.g. 'apktool/res/values/strings.xml' -> '/.../work/old_apktool/res/values/strings.xml'
         'jadx/sources/com/foo/Bar.java'  -> '/.../work/old_jadx/sources/com/foo/Bar.java'
    """
    mapping = {}
    if apktool_root.exists():
        for p in list_files(apktool_root):
            rel = os.path.relpath(p, apktool_root).replace("\\", "/")
            mapping[f"apktool/{rel}"] = p
    if jadx_root.exists():
        for p in list_files(jadx_root):
            rel = os.path.relpath(p, jadx_root).replace("\\", "/")
            mapping[f"jadx/{rel}"] = p
    return mapping

def should_include(rel: str, include_re: Optional[re.Pattern], exclude_re: Optional[re.Pattern]) -> bool:
    if include_re and not include_re.search(rel):
        return False
    if exclude_re and exclude_re.search(rel):
        return False
    return True

def write_all_diffs_gz(
    old_ns: dict,
    new_ns: dict,
    out_file: Path,
    include_pat: str,
    exclude_pat: Optional[str],
    logger: Logger,
    encoding: str = "utf-8",
):
    include_re = re.compile(include_pat) if include_pat else None
    exclude_re = re.compile(exclude_pat) if (exclude_pat and exclude_pat != "") else None

    all_keys = sorted(set(old_ns.keys()).union(new_ns.keys()))
    out_file.parent.mkdir(parents=True, exist_ok=True)

    total = len(all_keys)
    changed = added = removed = same = skipped = 0

    with gzip.open(out_file, "wb") as fh:
        def emit(line: str):
            fh.write((line + "\n").encode(encoding, errors="replace"))

        for idx, key in enumerate(all_keys, 1):
            if not should_include(key, include_re, exclude_re):
                skipped += 1
                continue

            a = old_ns.get(key)
            b = new_ns.get(key)
            a_exists = a is not None and a.exists()
            b_exists = b is not None and b.exists()

            a_text = read_text(a, encoding) if a_exists else ""
            b_text = read_text(b, encoding) if b_exists else ""

            # Tidy JADX noise on likely sources
            a_text = clean_noise(a_text, key)
            b_text = clean_noise(b_text, key)

            from difflib import unified_diff
            header_a = f"old/{key}"
            header_b = f"new/{key}"

            if not a_exists and b_exists:
                added += 1
                emit(f"--- {header_a}")
                emit(f"+++ {header_b}")
                for ln in unified_diff([], b_text.splitlines(), fromfile=header_a, tofile=header_b, n=3):
                    emit(ln)
            elif a_exists and not b_exists:
                removed += 1
                emit(f"--- {header_a}")
                emit(f"+++ {header_b}")
                for ln in unified_diff(a_text.splitlines(), [], fromfile=header_a, tofile=header_b, n=3):
                    emit(ln)
            else:
                if a_text == b_text:
                    same += 1
                else:
                    changed += 1
                    emit(f"--- {header_a}")
                    emit(f"+++ {header_b}")
                    for ln in unified_diff(a_text.splitlines(), b_text.splitlines(),
                                           fromfile=header_a, tofile=header_b, n=3):
                        emit(ln)

            if idx % 500 == 0:
                logger.log(f"  progress: {idx}/{total} items…")

    logger.log(f"Diff summary: changed={changed}, added={added}, removed={removed}, same={same}, skipped={skipped}")
    return {"changed": changed, "added": added, "removed": removed, "same": same, "skipped": skipped}

# -----------------------------
# Main
# -----------------------------
def main():
    parser = argparse.ArgumentParser(
        prog="apkdiff",
        description="Extract with apktool, deobfuscate+decompile with jadx, then write ONE gz unified diff."
    )
    # Positional inputs
    parser.add_argument("OLD_APK", help="Path to the OLD APK")
    parser.add_argument("NEW_APK", help="Path to the NEW APK")

    # Minimal, user-friendly options
    parser.add_argument("--out", default="./outputs", help="Output root directory (default: ./outputs)")
    parser.add_argument("--java", default=None, help="Path to Java binary (default: JAVA_HOME/bin/java or PATH)")
    parser.add_argument("--apktool", default=None, help="Path to apktool.jar (default: try ./apktool.jar)")
    parser.add_argument("--jadx", default=None, help="Path to jadx.jar or jadx-cli.jar (default: try ./jadx.jar or ./jadx-cli.jar)")
    parser.add_argument("--lib", action="append", default=[], help="Extra dependency JAR for JADX classpath (repeatable)")
    parser.add_argument("--threads", type=int, default=None, help="JADX worker threads (default: auto=all cores)")
    parser.add_argument("--xmx", default=None, help="JVM -Xmx value (e.g., 8g). Omit for auto≈80%% RAM; set 'none' to disable.")
    parser.add_argument("--include", default=".*", help="Regex of files to include in diff (default: .*)")
    parser.add_argument("--exclude", default=None, help="Regex of files to exclude from diff (default: none)")

    args = parser.parse_args()
    base_dir = Path(".").resolve()

    # Resolve tools
    java_bin = which_java(args.java)
    if not java_bin:
        print("ERROR: Java not found. Provide --java or set JAVA_HOME.", file=sys.stderr)
        sys.exit(2)

    apktool_jar, jadx_jar = detect_tools(args.apktool, args.jadx, base_dir)
    if not apktool_jar:
        print("ERROR: apktool.jar not found. Put it next to the script or use --apktool.", file=sys.stderr)
        sys.exit(2)
    if not jadx_jar:
        print("ERROR: jadx.jar / jadx-cli.jar not found. Put it next to the script or use --jadx.", file=sys.stderr)
        sys.exit(2)

    # Resources
    threads = args.threads if args.threads and args.threads > 0 else cpu_threads_auto()
    if args.xmx and args.xmx.lower() != "none":
        xmx = args.xmx if args.xmx.lower().startswith("-xmx") else f"-Xmx{args.xmx}"
    elif args.xmx and args.xmx.lower() == "none":
        xmx = None
    else:
        xmx = auto_xmx()

    # Output layout
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_root = Path(args.out).resolve() / f"apkdiff-{ts}"
    logs_dir = out_root / "logs"
    work_dir = out_root / "work"
    diffs_dir = out_root / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)

    logger = Logger(logs_dir / "run.log")
    logger.log("Started.")
    logger.log(f"Settings: threads(jadx)={threads}, xmx={xmx or 'default(JRE)'}")
    logger.log(f"Output root: {out_root}")

    # Versions
    java_ver = tool_versions(java_bin, apktool_jar, jadx_jar, xmx, logger)
    logger.log(f"Tool discovery: apktool={apktool_jar.name}, jadx={jadx_jar.name}, java={java_ver}")

    old_apk = Path(args.OLD_APK).resolve()
    new_apk = Path(args.NEW_APK).resolve()
    if not old_apk.exists() or not new_apk.exists():
        print("ERROR: OLD or NEW APK not found.", file=sys.stderr)
        sys.exit(2)

    # Work dirs
    old_apktool_dir = work_dir / "old_apktool"
    new_apktool_dir = work_dir / "new_apktool"
    old_jadx_dir    = work_dir / "old_jadx"
    new_jadx_dir    = work_dir / "new_jadx"

    # 1) apktool decode (just open)
    logger.log("apktool: decoding OLD_APK…"); apktool_decode(java_bin, apktool_jar, old_apk, old_apktool_dir, xmx, logger)
    logger.log("apktool: decoding NEW_APK…"); apktool_decode(java_bin, apktool_jar, new_apk, new_apktool_dir, xmx, logger)

    # 2) jadx deobfuscate + decompile (with optional libs)
    libs = [Path(p).resolve() for p in args.lib] if args.lib else []
    if libs: logger.log("jadx classpath: " + os.pathsep.join(str(p) for p in libs))

    logger.log("jadx: decompiling OLD_APK…"); jadx_decompile(java_bin, jadx_jar, old_apk, old_jadx_dir, threads, xmx, libs, logger)
    logger.log("jadx: decompiling NEW_APK…"); jadx_decompile(java_bin, jadx_jar, new_apk, new_jadx_dir, threads, xmx, libs, logger)

    # 3) Build namespaced file maps (apktool/* and jadx/*) and write ONE gz diff
    logger.log("Building file maps…")
    old_map = build_namespace_map(old_apktool_dir, old_jadx_dir)
    new_map = build_namespace_map(new_apktool_dir, new_jadx_dir)

    logger.log("Writing single gzipped unified diff…")
    all_diff_path = diffs_dir / "all.diff.gz"
    summary = write_all_diffs_gz(
        old_map, new_map, all_diff_path,
        include_pat=args.include, exclude_pat=args.exclude,
        logger=logger
    )

    # 4) Meta
    meta = {
        "tools": {
            "apktool": str(apktool_jar),
            "jadx": str(jadx_jar),
            "java": java_ver,
        },
        "inputs": {"old_apk": str(old_apk), "new_apk": str(new_apk), "libs": [str(p) for p in libs]},
        "settings": {"threads": threads, "xmx": xmx or "auto", "include": args.include, "exclude": args.exclude},
        "outputs": {
            "root": str(out_root),
            "log": str(logs_dir / "run.log"),
            "diff_gz": str(all_diff_path),
            "work_old_apktool": str(old_apktool_dir),
            "work_new_apktool": str(new_apktool_dir),
            "work_old_jadx": str(old_jadx_dir),
            "work_new_jadx": str(new_jadx_dir),
        },
        "summary": summary,
    }
    out_root.mkdir(parents=True, exist_ok=True)
    with open(out_root / "meta.json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)

    logger.log(f"Done. Outputs at: {out_root}")
    logger.close()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[ctrl-c] aborted", file=sys.stderr); sys.exit(130)
