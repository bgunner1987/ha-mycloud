"""Run tools/nas_sleep_check.sh in a real shell against a small fake NAS."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "nas_sleep_check.sh"
HA, OWN = "3202A8C0", "1402A8C0"  # 192.168.2.50 and 192.168.2.20, as in /proc/net/tcp

# Replaces sleep: advances the uptime. Every 200 s HA reads the web API and httpd writes
# to sda2; 100 s after that a file share process fetches a page from swap on sda1.
FAKE_SLEEP = """#!/bin/sh
read -r up _ < "$NAS/proc/uptime"; up=$((${up%.*} + $1)); echo "$up.00 0" > "$NAS/proc/uptime"
web=; writes=$((up / 200 * 2)); swapin=$(((up + 100) / 200))
[ $((up % 200)) -lt 3 ] && web=" 2: 6702A8C0:0050 HA_HEX:A001 01"
printf '8 0 sda %s 0 80 1 %s 0 800 1 0 0 0\n8 1 sda1 %s 0 80 1 0 0 0 1 0 0 0\n' \
    $swapin $writes $swapin > "$NAS/proc/diskstats"
printf '8 2 sda2 9 0 80 1 %s 0 800 1 0 0 0\n8 32 sdc 9 0 80 1 5 0 80 1 0 0 0\n' $writes >> "$NAS/proc/diskstats"
printf 'head\n 1: 6702A8C0:0016 OWN_HEX:D431 01\n 3: 6702A8C0:C001 04030201:01BB 01\n%s\n' "$web" > "$NAS/proc/net/tcp"
printf ' 4: 6702A8C0:01BD HA_HEX:C000 01 0:0 0:0 0 0 0 7777 1\n' >> "$NAS/proc/net/tcp"
echo "pswpin $swapin" > "$NAS/proc/vmstat"
echo "7 (smbd) S 1 7 7 0 -1 0 5 0 $swapin 0 1 1" > "$NAS/proc/7/stat"
printf 'read_bytes: 0\nwrite_bytes: %s\n' $((writes * 4096)) > "$NAS/proc/8/io"
[ -z "$REAL_WAIT" ] || exec /bin/sleep "$REAL_WAIT"
""".replace("HA_HEX", HA).replace("OWN_HEX", OWN)


@pytest.fixture
def nas(tmp_path):
    for folder in ("proc/net", "sys/block", "bin", "ram", "disk"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "sys/block/sda").symlink_to("../devices/ata1/sda")
    (tmp_path / "sys/block/sdc").symlink_to("../devices/usb1/sdc")
    (tmp_path / "proc/uptime").write_text("1010.00 0\n")
    (tmp_path / "proc/mounts").write_text(
        f"rootfs / rootfs rw 0 0\ntmpfs {tmp_path}/ram tmpfs rw 0 0\n"
        f"/dev/md1 {tmp_path}/disk ext4 rw 0 0\n"
    )
    (tmp_path / "proc/swaps").write_text("Filename Type Size Used Priority\n/dev/md0 partition 9 1 -2\n")
    (tmp_path / "proc/mdstat").write_text("md0 : active raid1 sdb1[1] sda1[0]\n      9 blocks\n")
    for pid, name, parent in ((7, "smbd", 1), (8, "httpd", 1), (9, "kworker/0:1", 2)):
        (tmp_path / f"proc/{pid}/fd").mkdir(parents=True)
        (tmp_path / f"proc/{pid}/comm").write_text(f"{name}\n")
        (tmp_path / f"proc/{pid}/stat").write_text(f"{pid} ({name}) S {parent} 1 1 0 -1 0 5 0 0 0 1 1\n")
    (tmp_path / "proc/7/fd/9").symlink_to("socket:[7777]")
    for name, text in {
        "sleep": FAKE_SLEEP,
        "smartctl": "#!/bin/sh\necho 'Device is in STANDBY mode, exit(3)'\nexit 3\n",
    }.items():
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    env = {
        **os.environ,
        "NAS": str(tmp_path),
        "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
        "SSH_CONNECTION": "192.168.2.20 54321 192.168.2.103 22",
        "MYCLOUD_CHECK_PROC": f"{tmp_path}/proc",
        "MYCLOUD_CHECK_SYS": f"{tmp_path}/sys",
        "MYCLOUD_CHECK_DIR": f"{tmp_path}/disk {tmp_path}/ram",
        "MYCLOUD_CHECK_SECONDS": "650",
        "MYCLOUD_CHECK_ROUNDS": "1",
    }
    subprocess.run([f"{tmp_path}/bin/sleep", "0"], env=env, check=True)
    return tmp_path, env


def test_report_names_the_cause_and_leaves_nothing_on_the_disks(nas):
    root, env = nas
    # Read from stdin, as with: ssh NAS "sh -s 60" < nas_sleep_check.sh
    with SCRIPT.open() as script:
        result = subprocess.run(
            ["sh", "-s", "1"], stdin=script, env=env, capture_output=True,
            text=True, timeout=60, check=False,
        )
    report = result.stdout
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "beobachtet sda fuer" in report  # the USB disk sdc is left out
    assert "sda: 100 % der Zeit geschlafen, jetzt STANDBY, laengste Ruhepause 1:40 min" in report
    assert "Auslagerung liegt auf: sdb1 sda1, swappiness" in report
    assert "   httpd smbd\n" in report  # no kernel threads
    # A page from swap woke the disk, and the report says for which computer.
    assert ", Platte GEWECKT: sda1(1R/0W, Auslagerung)\n" in report
    assert "          1 Speicherseite(n) aus der Auslagerung zurueckgeholt\n" in report
    assert "          smbd fuer 192.168.2.50: 1 x auf Speicher gewartet\n" in report
    # The other half came from the web API.
    assert ", Platte GEWECKT: sda2(0R/2W)\n          Web/API-Verbindung 0 s davor\n" in report
    assert "          httpd: 8 KB geschrieben\n" in report
    assert "Web/API-Abrufe: 3, davon mit Plattenzugriff in den naechsten 35 s: 3" in report
    # Neither the own SSH session nor public addresses appear.
    assert "192.168.2.20" not in report
    assert "1.2.3.4" not in report
    assert "ausgehend  Internet" in report
    assert list((root / "disk").iterdir()) == []
    assert [item.name for item in (root / "ram").iterdir()] == ["mycloud_sleep_report.txt"]


def test_ctrl_c_still_prints_the_report(nas):
    root, env = nas
    process = subprocess.Popen(
        ["sh", str(SCRIPT), "60"], env={**env, "REAL_WAIT": "0.05", "MYCLOUD_CHECK_SECONDS": "36000"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        notes = list((root / "ram").glob("*/notes"))
        if notes and notes[0].read_text().count("\n") > 5:
            break
        time.sleep(0.05)
    os.killpg(process.pid, signal.SIGINT)
    output, _ = process.communicate(timeout=20)
    assert process.returncode == 0
    assert "Ende des Berichts" in output
    assert [item.name for item in (root / "ram").iterdir()] == ["mycloud_sleep_report.txt"]


def test_background_run_survives_logout_and_can_be_ended(nas):
    root, env = nas
    env = {**env, "REAL_WAIT": "0.05", "MYCLOUD_CHECK_SECONDS": "36000"}
    start = ["sh", str(SCRIPT), "480", "hintergrund"]
    result = subprocess.run(start, env=env, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0
    assert "480 Minuten im Hintergrund" in result.stdout
    pid = int((root / "ram/mycloud_sleep_check.pid").read_text())
    report = root / "ram/mycloud_sleep_report.txt"
    try:
        assert "laeuft noch" in report.read_text()
        second = subprocess.run(start, env=env, capture_output=True, text=True, timeout=10, check=False)
        assert second.returncode == 1
        assert "laeuft schon" in second.stdout
        os.kill(pid, signal.SIGHUP)  # logging out
        time.sleep(0.5)
        assert "laeuft noch" in report.read_text()
    finally:
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 10
    while "Ende des Berichts" not in report.read_text() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "Ende des Berichts" in report.read_text()
    while (root / "ram/mycloud_sleep_check.pid").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [item.name for item in (root / "ram").iterdir()] == ["mycloud_sleep_report.txt"]


def test_refuses_to_keep_notes_on_the_disks(nas):
    root, env = nas
    result = subprocess.run(
        ["sh", str(SCRIPT), "1"], env={**env, "MYCLOUD_CHECK_DIR": f"{root}/disk"},
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 1
    assert "Abbruch" in result.stdout
    assert list((root / "disk").iterdir()) == []


def test_stops_at_once_when_the_measurement_does_not_work(nas):
    root, env = nas
    awk = root / "bin" / "awk"
    awk.write_text(
        "#!/bin/sh\ncase \"$*\" in *own_port*) echo 'awk: broken' >&2; exit 1;; esac\n"
        "PATH=/usr/bin:/bin exec awk \"$@\"\n"
    )
    awk.chmod(0o755)
    result = subprocess.run(
        ["sh", str(SCRIPT), "60"], env=env, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 1
    assert "funktioniert auf dieser NAS nicht" in result.stdout
    assert "awk: broken" in result.stdout
    assert list((root / "ram").iterdir()) == []


def test_awk_code_avoids_what_busybox_1_30_takes_for_a_function_call():
    """My Cloud OS 5 ships BusyBox 1.30.1, where `text (a ? b : c)` is a call."""
    code = "\n".join(
        re.sub(r'"[^"]*"', '""', line)
        for line in SCRIPT.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )
    calls = set(re.findall(r"\b([A-Za-z_]\w*) \(", code))
    assert calls <= {"if", "for", "while", "in", "return", "print", "printf"}
