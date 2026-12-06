#!/usr/bin/env python3
"""Reproduce the article's numbers and figures with one command.

    python3 reproduce_all.py --quick    about 2 minutes: install, run the tests, and check every
                                        reported number against the stored outputs (no data download)
    python3 reproduce_all.py            about 1.5 hours: also download the two data archives (about
                                        2 GB) and rerun both offline replays (Parts 1 and 2 of README.md)

The script creates the virtual environment .venv with the pinned packages of requirements-lock.txt,
downloads both data archives from the GitHub releases and checks their SHA-256, extracts them (and
then deletes the ZIP files), runs the two replay commands of README.md, and writes a summary. Everything that it writes goes to the
folder replication/ (or --work-dir) and to .venv. Run the same command again to resume: finished
steps are skipped. The script itself uses only the Python standard library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK = ROOT / "requirements-lock.txt"
VENV = ROOT / ".venv"
RELEASES = "https://github.com/silviuburz/polymarket-copy-trading-audit/releases/download"
ARCHIVES = (
    {"part": 1, "name": "Archive 1 (core backtest and sensitivity grid)", "tag": "frl-v1",
     "file": "polymarket-copy-trading-data.zip", "folder": "polymarket-copy-trading-data",
     "bytes": 1_039_964_039, "sha256": "bfe5a9c1fd292e4874ff3e4c66f7e8e91cca52e9395c5863f6054e9fd1222356"},
    {"part": 2, "name": "Archive 2 (order-book, oracle-timing, midrange, and API checks)", "tag": "frl-r1",
     "file": "polymarket-copy-trading-r1-data.zip", "folder": "polymarket-copy-trading-r1-data",
     "bytes": 1_037_561_640, "sha256": "037859f68346236a519a8303e28c42ed6ca984ddaf3d6e42c9dca1799418ccf9"},
)
GIB = 1024 ** 3
RESERVE_GIB = 15  # both replays stop when the output disk has less than 15 GiB free
WORK_GIB = 4  # working files above the reserve: at most 2.5 GiB in the reference run, plus a margin
VENV_GIB = 1
TESTED_PYTHON = (3, 12)
MINUTES = {1: 75, 2: 12}  # reference run: Ubuntu 24.04, Python 3.12.3, 2 virtual CPUs, 8 GB of memory
FRL_FIGURES = {1: ("Figure_1", "Figure_3", "Figure_4"), 2: ("Figure_2",)}  # article figures drawn after each part


class Failure(Exception):
    """A problem that the user can fix; the message says how."""

    def __init__(self, message: str, hints: list[str] | None = None, code: int = 2):
        super().__init__(message)
        self.hints = hints or []
        self.code = code


class Log:
    def __init__(self):
        self.file = None

    def open(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = path.open("a", encoding="utf-8")

    def raw(self, text: str) -> None:
        print(text, flush=True)
        if self.file:
            self.file.write(text + "\n")
            self.file.flush()

    def __call__(self, message: str = "") -> None:
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        for line in str(message).splitlines() or [""]:
            self.raw(f"{stamp}  {line}")


LOG = Log()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def free_gib(path: Path) -> float:
    return shutil.disk_usage(existing(path)).free / GIB


def existing(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def run(command: list, *, heartbeat: str | None = None) -> tuple[int, list[str]]:
    """Run a command from the checkout root; show and log its output; return the exit code and the lines."""
    shown = " ".join(str(part) for part in command)
    LOG(f"$ {shown}")
    env = dict(os.environ, PYTHONNOUSERSITE="1", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    process = subprocess.Popen([str(part) for part in command], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    lines, last = [], [time.monotonic()]
    started = time.monotonic()

    def beat() -> None:
        while process.poll() is None:
            time.sleep(5)
            if heartbeat and time.monotonic() - last[0] >= 300 and process.poll() is None:
                LOG(f"... {heartbeat} is still running ({(time.monotonic() - started) / 60:.0f} min so far)")
                last[0] = time.monotonic()

    threading.Thread(target=beat, daemon=True).start()
    for line in process.stdout:
        line = line.rstrip()
        lines.append(line)
        LOG.raw(f"    {line}")
        last[0] = time.monotonic()
    return process.wait(), lines


def check_platform(args) -> None:
    LOG(f"Checkout: {ROOT}")
    LOG(f"This computer: {platform.system()} {platform.release()} ({platform.machine()}); "
        f"Python {platform.python_version()} at {sys.executable}")
    if sys.version_info < (3, 11):
        raise Failure(f"Python {platform.python_version()} is too old for the pinned packages.",
                      ["Install Python 3.12 and run: python3.12 reproduce_all.py",
                       "Ubuntu or Debian: sudo apt install python3.12 python3.12-venv"])
    if os.name == "nt":
        LOG("Note: the full replays were tested on Linux. On Windows, if a step fails, use WSL 2 (Ubuntu).")
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / GIB
    except (AttributeError, ValueError, OSError):
        memory = None
    if memory is not None and memory < 7 and not args.quick:
        LOG(f"Warning: this computer has {memory:.1f} GiB of memory; the replays were run with 8 GB.")


def ensure_environment(python: str) -> Path:
    marker = VENV / ".reproduce_all_requirements_sha256"
    wanted = sha256(LOCK)
    interpreter = venv_python()
    if not interpreter.exists() and not (shutil.which(python) or Path(python).is_file()):
        raise Failure(f"Python interpreter not found: {python}", ["Give an existing Python 3.12 with --python."])
    if interpreter.exists() and marker.is_file() and marker.read_text(encoding="utf-8").strip() == wanted:
        LOG("Python environment: .venv already has the pinned packages.")
    else:
        if not interpreter.exists():
            LOG(f"Creating the Python environment .venv with {python} ...")
            code, _ = run([python, "-m", "venv", str(VENV)])
            if code != 0 or not interpreter.exists():
                shutil.rmtree(VENV, ignore_errors=True)
                raise Failure("Could not create the virtual environment .venv.",
                              ["Ubuntu or Debian: sudo apt install python3-venv (or python3.12-venv), "
                               "then run this command again.",
                               "Or choose another Python 3.12 with --python /path/to/python3.12"])
        LOG("Installing the pinned packages of requirements-lock.txt (about 1 minute) ...")
        code, _ = run([interpreter, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                       "-r", LOCK])
        if code != 0:
            raise Failure("Installing the pinned packages failed (see the pip output above).",
                          ["Check the internet connection, then run this command again.",
                           "The package was tested with Python 3.12. On another version, a pinned package may "
                           "have no prebuilt wheel: install Python 3.12 and run python3.12 reproduce_all.py "
                           "(delete the folder .venv first)."])
        marker.write_text(wanted + "\n", encoding="utf-8")
    code, lines = run([interpreter, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"])
    version = lines[-1] if lines else "?"
    if tuple(int(part) for part in version.split(".")[:2]) != TESTED_PYTHON:
        LOG(f"Note: .venv uses Python {version}; the reference runs used Python 3.12.")
    return interpreter


def quick_checks(python: Path, work: Path) -> dict:
    LOG("")
    LOG("Quick checks (no data needed)")
    results = {}
    code, lines = run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    passed = next((m.group(0) for line in reversed(lines) for m in [re.search(r"\d+ passed.*", line)] if m), "")
    results["unit tests"] = {"passed": code == 0, "details": passed.strip("= ") or f"exit code {code}"}
    code, lines = run([python, "tools/frl_r1_results_index.py", "--check"])
    results["results index (Part 2 numbers against the stored outputs)"] = {
        "passed": code == 0, "details": lines[-1] if lines else f"exit code {code}"}
    out = work / "quick" / "primary_ledger.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    code, lines = run([python, "tools/verify_copy_trading_results.py", "--out", out])
    results["primary ledger (Part 1 headline returns from the checked-in ledgers)"] = {
        "passed": code == 0, "details": lines[-1] if lines else f"exit code {code}"}
    return results


def zip_is_valid(archive: dict, path: Path) -> bool:
    if not path.is_file() or path.stat().st_size != archive["bytes"]:
        return False
    LOG(f"Checking the SHA-256 of {path.name} ...")
    return sha256(path) == archive["sha256"]


def check_disk(work: Path, archives: list[dict], venv_ready: bool) -> None:
    # An extracted folder is about the size of its ZIP. Each ZIP is deleted once it is extracted, so it
    # needs space only before the replays start, and the reserve below covers it.
    data = work / "data"
    need = sum(archive["bytes"] for archive in archives if not (data / archive["folder"]).is_dir())
    same_disk = existing(VENV.parent).stat().st_dev == existing(work).stat().st_dev
    if not venv_ready and same_disk:
        need += VENV_GIB * GIB
    need_gib = need / GIB + RESERVE_GIB + WORK_GIB
    free = free_gib(work)
    LOG(f"Disk: {free:.1f} GiB free at {work}; this run needs about {need_gib:.1f} GiB "
        f"({need / GIB:.1f} for the data and .venv, {RESERVE_GIB} that the replays keep free, "
        f"{WORK_GIB} for their working files).")
    if free < need_gib:
        raise Failure(f"Not enough free disk space: {free:.1f} GiB free, about {need_gib:.1f} GiB needed.",
                      [f"Free about {need_gib - free:.1f} GiB on that disk, then run this command again.",
                       "Or put the data and outputs on a larger disk: --work-dir /path/on/larger/disk"])


def download(archive: dict, target: Path) -> None:
    url = f"{RELEASES}/{archive['tag']}/{archive['file']}"
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    LOG(f"Downloading {archive['name']}: {archive['bytes'] / 1e9:.2f} GB from {url}")
    for attempt in range(1, 7):
        start = part.stat().st_size if part.is_file() else 0
        if start > archive["bytes"]:
            part.unlink()
            start = 0
        if start == archive["bytes"]:
            break
        headers = {"User-Agent": "reproduce_all.py"}
        if start:
            headers["Range"] = f"bytes={start}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
                if start and response.status != 206:
                    start = 0
                done, shown, tick = start, -1, time.monotonic()
                with part.open("ab" if start else "wb") as handle:
                    for chunk in iter(lambda: response.read(1024 * 1024), b""):
                        handle.write(chunk)
                        done += len(chunk)
                        percent = int(100 * done / archive["bytes"])
                        if percent // 10 != shown // 10 or time.monotonic() - tick > 60:
                            LOG(f"    {percent}% ({done / 1e9:.2f} of {archive['bytes'] / 1e9:.2f} GB)")
                            shown, tick = percent, time.monotonic()
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            if "CERTIFICATE_VERIFY_FAILED" in str(error) and shutil.which("curl"):
                LOG("Python could not check the server certificate; downloading with curl instead.")
                code, _ = run(["curl", "-L", "--fail", "--retry", "5", "-C", "-", "-o", part, url])
                if code == 0:
                    break
            delay = min(60, 5 * attempt)
            LOG(f"Download interrupted ({error}); retrying in {delay} s (attempt {attempt} of 6) ...")
            time.sleep(delay)
    if not part.is_file() or part.stat().st_size != archive["bytes"]:
        raise Failure(f"Could not download {archive['file']}.",
                      ["Check the internet connection, then run this command again (the download resumes).",
                       f"Or download it in a browser from {url} and put it in {target.parent}"])
    LOG(f"Checking the SHA-256 of {part.name} ...")
    if sha256(part) != archive["sha256"]:
        part.unlink()
        raise Failure(f"The downloaded {archive['file']} has the wrong SHA-256 and was deleted.",
                      ["Run this command again to download it again."])
    part.replace(target)
    LOG(f"Downloaded and checked {target.name}.")


def extract(archive: dict, zip_path: Path, data: Path) -> Path:
    final = data / archive["folder"]
    if final.is_dir():
        LOG(f"{archive['folder']}/ is already extracted (the replay checks every file against its manifest).")
        return final
    temp = data / f".extracting-{archive['folder']}"
    shutil.rmtree(temp, ignore_errors=True)
    LOG(f"Extracting {zip_path.name} ...")
    with zipfile.ZipFile(zip_path) as bundle:
        for member in bundle.infolist():
            target = (temp / member.filename).resolve()
            if target != temp.resolve() and temp.resolve() not in target.parents:
                raise Failure(f"{zip_path.name} contains a path outside its folder: {member.filename}")
        bundle.extractall(temp)
    (temp / archive["folder"]).rename(final)
    shutil.rmtree(temp, ignore_errors=True)
    return final


def prepare_data(work: Path, archives: list[dict]) -> dict:
    data = work / "data"
    folders = {}
    for archive in archives:
        LOG("")
        target = data / archive["file"]
        if not (data / archive["folder"]).is_dir():
            if zip_is_valid(archive, target):
                LOG(f"{target.name} is already downloaded and checked.")
            else:
                if target.is_file():
                    LOG(f"{target.name} is incomplete or damaged; downloading it again.")
                    target.unlink()
                download(archive, target)
        folders[archive["part"]] = extract(archive, target, data)
        if target.is_file():
            target.unlink()
            LOG(f"Deleted {target.name} to save disk space (the replay checks every extracted file).")
    return folders


def finished(out: Path) -> dict | None:
    report = out / "reproduction_report.json"
    if report.is_file():
        payload = json.loads(report.read_text(encoding="utf-8"))
        if payload.get("complete_reproduction"):
            return payload
    return None


def clear_unfinished(out: Path, logs: Path) -> None:
    """Keep the log of an unfinished earlier attempt, then remove its output folder (a replay needs a new one)."""
    if not out.exists():
        return
    if not ((out / "reproduction_report.json").is_file() or (out / "reproduction.log").is_file()):
        raise Failure(f"{out} exists but is not a replay output.", [f"Move or delete {out}, then run again."])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    logs.mkdir(parents=True, exist_ok=True)
    for name in ("reproduction.log", "reproduction_report.json"):
        if (out / name).is_file():
            shutil.copy2(out / name, logs / f"{out.name}_unfinished_{stamp}_{name}")
    LOG(f"Removing the unfinished output folder {out} (its log is kept in {logs}).")
    shutil.rmtree(out)


def run_part(number: int, command: list, out: Path, logs: Path, title: str) -> dict:
    LOG("")
    done = finished(out)
    if done:
        LOG(f"Part {number} ({title}) is already complete in {out}; skipped.")
        return done
    clear_unfinished(out, logs)
    free = free_gib(out.parent)
    if free < RESERVE_GIB + WORK_GIB:
        raise Failure(f"Part {number} needs at least {RESERVE_GIB + WORK_GIB} GiB free at {out.parent}; "
                      f"{free:.1f} GiB is free.", ["Free some space, or use --work-dir on a larger disk."])
    LOG(f"Part {number}: {title}. This takes about {MINUTES[number]} minutes on the reference machine; "
        f"progress appears below and in {out / 'reproduction.log'}.")
    code, _ = run(command, heartbeat=f"Part {number}")
    report = finished(out)
    if code != 0 or not report:
        raise Failure(f"Part {number} did not finish (exit code {code}).",
                      [f"The last lines above and {out / 'reproduction.log'} name the step that stopped.",
                       "If it stopped for disk space, free some space and run this command again; "
                       "finished parts are kept.",
                       f"If it says that an input file is missing or differs from the manifest, delete "
                       f"{out.parent / 'data'} and run this command again (the archives are downloaded again)."],
                      code=1)
    return report


def figure_names(names: tuple[str, ...]) -> str:
    numbers = [name.split("_")[1] for name in names]
    if len(numbers) == 1:
        return f"Figure {numbers[0]}"
    return "Figures " + ", ".join(numbers[:-1]) + f", and {numbers[-1]}"


def frl_figures(python: Path, out: Path, part: int) -> str:
    """Draw the article figures whose inputs a part recomputes, from that part's outputs."""
    folder = out / "figures" / "frl"
    names = FRL_FIGURES[part]
    if all((folder / f"{name}.pdf").is_file() for name in names):
        return f"{folder} (already rendered)"
    code, _ = run([python, "docs/research/paper_copy_trading/submission/figures/scripts/make_frl_figures.py",
                   "--only", *(name.split("_")[1] for name in names),
                   "--metrics-dir", out / "analysis" / "metrics_v2", "--out-dir", folder])
    if code != 0:
        raise Failure(f"Rendering the article's {figure_names(names)} failed (see the output above).", code=1)
    return str(folder)


def summarize(work: Path, results: dict, started: datetime) -> bool:
    ok = all(row["passed"] for row in results.values())
    ended = datetime.now(timezone.utc)
    lines = [
        "# Replication summary", "",
        f"Run: {started:%Y-%m-%d %H:%M} to {ended:%H:%M} UTC on {platform.system()} {platform.release()} "
        f"({platform.machine()}); checkout {ROOT}.", "",
        "| check | result | details |", "|---|---|---|",
        *(f"| {name} | {'passed' if row['passed'] else 'FAILED'} | {row['details']} |"
          for name, row in results.items()),
        "", "All checks passed." if ok else "At least one check failed; see the log in logs/.", "",
    ]
    (work / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")
    (work / "summary.json").write_text(json.dumps(
        {"started_utc": started.isoformat(timespec="seconds"), "ended_utc": ended.isoformat(timespec="seconds"),
         "passed": ok, "results": results}, indent=2) + "\n", encoding="utf-8")
    LOG("")
    LOG("=" * 72)
    for name, row in results.items():
        LOG(f"{'PASSED' if row['passed'] else 'FAILED'}  {name}: {row['details']}")
    LOG("=" * 72)
    LOG(f"{'All checks passed.' if ok else 'At least one check FAILED.'} Summary: {work / 'SUMMARY.md'}")
    return ok


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument("--quick", action="store_true",
                        help="only the tests and the checks of the stored outputs (no data download)")
    parser.add_argument("--part", choices=("1", "2", "all"), default="all",
                        help="run only Part 1 or Part 2 (default: both)")
    parser.add_argument("--work-dir", type=Path, default=ROOT / "replication",
                        help="folder for the data, the outputs, and the logs (default: replication/)")
    parser.add_argument("--python", default=sys.executable,
                        help="Python 3.12 interpreter for the virtual environment (default: the one running this)")
    args = parser.parse_args(argv)
    work = args.work_dir.resolve()
    started = datetime.now(timezone.utc)
    LOG.open(work / "logs" / f"reproduce_all_{started:%Y%m%dT%H%M%SZ}.log")
    LOG(f"reproduce_all.py: {'quick checks' if args.quick else 'full replication'} (log in {work / 'logs'})")
    results = {}
    try:
        check_platform(args)
        parts = [] if args.quick else ([1, 2] if args.part == "all" else [int(args.part)])
        # Part 2 also reads Archive 1. A part that is already complete needs neither data nor disk space.
        pending = [part for part in parts if not finished(work / f"part{part}")]
        archives = [a for a in ARCHIVES if a["part"] in pending or (2 in pending and a["part"] == 1)]
        if pending:
            check_disk(work, archives, venv_python().exists())
        python = ensure_environment(args.python)
        results.update(quick_checks(python, work))
        if parts and not all(row["passed"] for row in results.values()):
            raise Failure("A quick check failed (see above), so the replays were not started.", code=1)
        if parts:
            prepare_data(work, archives)
            folders = {archive["part"]: work / "data" / archive["folder"] for archive in ARCHIVES}
            logs = work / "logs"
            if 1 in parts:
                out = work / "part1"
                report = run_part(1, [python, "tools/reproduce_copy_trading.py", "--data-root", folders[1],
                                      "--out", out], out, logs, "core backtest, sensitivity grid, and figures")
                results["Part 1 replay (Tables 1-5, A-D, S1-S13; Figures 1, 3, 4, S1-S2)"] = {
                    "passed": True,
                    "details": f"complete: {len(report.get('components', {}))} components and "
                               f"{len(report.get('outputs', []))} outputs matched the stored references in "
                               f"{report.get('elapsed_seconds', 0) / 60:.0f} min; figures in {out / 'figures'}"}
                results[f"Article {figure_names(FRL_FIGURES[1])} drawn from the Part 1 outputs"] = {
                    "passed": True, "details": frl_figures(python, out, 1)}
            if 2 in parts:
                out = work / "part2"
                report = run_part(2, [python, "tools/reproduce_frl_r1.py", "--data-root", folders[2],
                                      "--v1-data-root", folders[1], "--out", out], out, logs,
                                  "order-book, oracle-timing, midrange, and API checks")
                steps = report.get("steps", {})
                values = sum(step.get("checked_values", 0) for step in steps.values())
                results["Part 2 replay (Appendix E, Table 4 midrange row, related text)"] = {
                    "passed": True,
                    "details": f"complete: {len(steps)} steps, {values:,} values matched the stored references in "
                               f"{report.get('elapsed_seconds', 0) / 60:.0f} min"}
                results[f"Article {figure_names(FRL_FIGURES[2])} drawn from the Part 2 outputs"] = {
                    "passed": True, "details": frl_figures(python, out, 2)}
        return 0 if summarize(work, results, started) else 1
    except Failure as error:
        LOG("")
        LOG(f"STOPPED: {error}")
        for hint in error.hints:
            LOG(f"  - {hint}")
        results["run"] = {"passed": False, "details": f"stopped: {error}"}
        summarize(work, results, started)
        return error.code
    except KeyboardInterrupt:
        LOG("")
        LOG("Stopped by the user. Run the same command again to continue; finished steps are skipped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
