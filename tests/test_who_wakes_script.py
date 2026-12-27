"""Run tools/nas_who_wakes.sh in a real shell against a small fake kernel log."""

from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "nas_who_wakes.sh"

# Replaces sleep: advances the uptime. While the kernel's access log is on, a file share
# process touches a file every 900 s, and the kernel writes it to the disks 5 s later.
FAKE_SLEEP = r"""#!/bin/sh
read -r up _ < "$NAS/proc/uptime"; old=${up%.*}; up=$((old + $1)); echo "$up.00 0" > "$NAS/proc/uptime"
log() { n=$(cat "$NAS/seq"); echo $((n + 1)) > "$NAS/seq"; echo "7,$n,$(($1 + 40))000000,-;$2" >> "$NAS/kmsg"; }
if [ $((up / 900)) -gt $((old / 900)) ] && [ "$(cat "$NAS/proc/sys/vm/block_dump")" = 1 ]; then
    log $up 'xmldb(5): dirtied inode 3 (flash.db) on mmcblk0p2'
    log $up 'smbd(7): dirtied inode 12 (.probe (1)) on md1'
    log $((up + 5)) 'jbd2/md1-8(9): WRITE block 2048 on md1 (8 sectors)'
    log $((up + 5)) 'jbd2/md1-8(9): WRITE block 2056 on md1 (8 sectors)'
fi
if [ $((up / 700)) -gt $((old / 700)) ] && [ -n "$UNLOGGED" ]; then
    echo "8 0 sda $((up + 9)) 0 0 0 0 0 0 0" > "$NAS/proc/diskstats"
fi
[ -z "$REAL_WAIT" ] || exec /bin/sleep "$REAL_WAIT"
"""

# Reading the real /dev/kmsg never ends by itself.
FAKE_CAT = """#!/bin/sh
case $1 in */kmsg) /bin/cat "$1"; exec /bin/sleep 60;; esac
exec /bin/cat "$@"
"""

# The read of the self-test, which the kernel logs unless SILENT is set
FAKE_DD = """#!/bin/sh
[ -n "$SILENT" ] || [ "$(cat "$NAS/proc/sys/vm/block_dump")" != 1 ] ||
    echo "7,7,1040000000,-;dd(3): READ block 800 on sda (8 sectors)" >> "$NAS/kmsg"
echo "1+0 records in" >&2
"""


@pytest.fixture
def nas(tmp_path):
    for folder in ("proc/net", "proc/sys/vm", "proc/sys/kernel", "proc/7/fd", "bin", "ram", "disk"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "proc/uptime").write_text("1000.00 0\n")
    (tmp_path / "proc/sys/vm/block_dump").write_text("0\n")
    (tmp_path / "proc/mounts").write_text(
        f"rootfs / rootfs rw 0 0\ntmpfs {tmp_path}/ram tmpfs rw 0 0\n/dev/md1 {tmp_path}/disk ext4 rw 0 0\n"
    )
    (tmp_path / "proc/diskstats").write_text("8 0 sda 5 0 0 0 7 0 0 0\n9 1 md1 5 0 0 0 7 0 0 0\n")
    (tmp_path / "proc/sys/kernel/osrelease").write_text("4.14.22\n")
    (tmp_path / "proc/sys/kernel/printk").write_text("4 4 1 7\n")
    (tmp_path / "proc/7/comm").write_text("smbd\n")
    (tmp_path / "proc/7/fd/9").symlink_to("socket:[7777]")
    (tmp_path / "proc/net/tcp").write_text(
        "head\n 4: 6702A8C0:01BD 3202A8C0:C000 01 0:0 0:0 0 0 0 7777 1\n"
    )
    # An old entry must not show up; the marker of the script gets its place in the log here.
    (tmp_path / "kmsg").write_text(
        "7,5,900000000,-;old(1): WRITE block 1 on md1 (8 sectors)\n 7,6 continued\n7,7,1040000000,-;now\n"
    )
    (tmp_path / "seq").write_text("8\n")
    for name, text in {"sleep": FAKE_SLEEP, "cat": FAKE_CAT, "dd": FAKE_DD}.items():
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    env = {
        **os.environ,
        "NAS": str(tmp_path),
        "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
        "MYCLOUD_CHECK_PROC": f"{tmp_path}/proc",
        "MYCLOUD_CHECK_KMSG": f"{tmp_path}/kmsg",
        "MYCLOUD_CHECK_DIR": f"{tmp_path}/disk {tmp_path}/ram",
        "MYCLOUD_CHECK_SECONDS": "2000",
        "REAL_WAIT": "0.03",
    }
    return tmp_path, env


def wait_for(report: Path, text: str) -> str:
    deadline = time.monotonic() + 30
    while text not in report.read_text() and time.monotonic() < deadline:
        time.sleep(0.05)
    return report.read_text()


def test_names_program_file_and_computer(nas):
    root, env = nas
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "65 Minuten im Hintergrund" in result.stdout
    report = wait_for(root / "ram/mycloud_wer_weckt.txt", "Ende des Berichts")
    first = '   smbd fuer 192.168.2.50: aendert ".probe (1)" auf md1  [1 x]\n'
    assert first + "   jbd2/md1-8: schreibt auf md1  [2 x]\n" in report
    assert "  nach 14:5" in report or "  nach 15:0" in report
    assert report.count(first) == 2
    assert "old: " not in report  # from before the start
    assert "flash.db" not in report  # not on the disks
    assert "awk" not in report
    assert "dd: " not in report  # the self-test itself
    assert "stiegen in 0 Abschnitten" in report
    assert (root / "proc/sys/vm/block_dump").read_text() == "0\n"
    assert list((root / "disk").iterdir()) == []


def test_ending_early_restores_the_kernel_setting(nas):
    root, env = nas
    env = {**env, "REAL_WAIT": "0.1", "MYCLOUD_CHECK_SECONDS": "360000"}
    start = ["sh", str(SCRIPT), "600"]
    subprocess.run(start, env=env, capture_output=True, timeout=10, check=True)
    switch, report = root / "proc/sys/vm/block_dump", root / "ram/mycloud_wer_weckt.txt"
    pid = int((root / "ram/mycloud_wer_weckt.d/pid").read_text())
    try:
        wait_for(switch, "1")
        second = subprocess.run(start, env=env, capture_output=True, text=True, timeout=10, check=False)
        assert second.returncode == 1
        assert "laeuft schon" in second.stdout
        os.kill(pid, signal.SIGHUP)  # logging out
        time.sleep(0.5)
        assert "laeuft noch" in report.read_text()
    finally:
        os.kill(pid, signal.SIGTERM)
    assert "Ende des Berichts" in wait_for(report, "Ende des Berichts")
    assert switch.read_text() == "0\n"


def test_lists_accesses_that_the_log_does_not_explain(nas):
    root, env = nas
    env = {**env, "UNLOGGED": "1", "MYCLOUD_CHECK_SECONDS": "600"}
    subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, timeout=10, check=True)
    report = wait_for(root / "ram/mycloud_wer_weckt.txt", "Ende des Berichts")
    assert "Das Protokoll nennt keine Zugriffe" in report
    assert "stiegen in 1 Abschnitten" in report
    assert "Davon ohne Eintrag im Protokoll: 1\n" in report
    assert re.search(r"^   \d\d:\d\d:\d\d  +sda\[\d+R/-?\d+W\]$", report, re.MULTILINE)


@pytest.mark.parametrize(("silent", "code", "text"), [("", 0, "in Ordnung"), ("1", 1, "4.14.22")])
def test_self_test_shows_whether_the_log_works(nas, silent, code, text):
    root, env = nas
    result = subprocess.run(
        ["sh", str(SCRIPT), "test"],
        env={**env, "SILENT": silent},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == code, result.stderr
    assert text in result.stdout
    assert ("NICHT in Ordnung" in result.stdout) == bool(silent)
    assert (root / "proc/sys/vm/block_dump").read_text() == "0\n"
    assert not (root / "ram/mycloud_wer_weckt.txt").exists()


def test_stops_when_the_kernel_cannot_do_it(nas):
    root, env = nas
    (root / "proc/sys/vm/block_dump").unlink()
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10, check=False
    )
    assert result.returncode == 1
    assert "geht hier nicht" in result.stdout


def test_deletes_nothing_and_suits_busybox_1_30():
    lines = [line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#")]
    assert not any(re.search(r"\b(rm|rmdir|unlink)\b", line) for line in lines)
    code = "\n".join(re.sub(r'"[^"]*"', '""', line) for line in lines)
    calls = set(re.findall(r"\b([A-Za-z_]\w*) \(", code))
    assert calls <= {"if", "for", "while", "in", "return", "print", "printf"}
