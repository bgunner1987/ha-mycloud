"""Check tools/nas_file_watch.py with real files and made-up events."""

from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "nas_file_watch.py"
NO_PID = 99_999_999  # higher than any real process number


@pytest.fixture(name="tool")
def tool_fixture():
    spec = importlib.util.spec_from_file_location("nas_file_watch", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_finds_the_disks_and_their_counters(tool):
    mounts = (
        "/dev/root / ext4 rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n"
        "/dev/md1 /mnt/HD/HD_a2 ext4 rw,noatime 0 0\n/dev/sda4 /mnt/HD_a4 ext4 rw 0 0\n"
    )
    assert tool.disk_mounts(mounts) == [("/mnt/HD/HD_a2", "rw,noatime"), ("/mnt/HD_a4", "rw")]
    stats = "8 0 sda 5 0 0 0 7 0 0 0\n8 1 sda1 1 0 0 0 1 0 0 0\n9 1 md1 5 0 0 0 7 0 0 0\n"
    assert tool.disk_counters(stats) == {"sda": (5, 7)}


@pytest.mark.parametrize(
    ("table", "local", "remote"),
    [
        ("tcp", "6702A8C0:01BD", "3202A8C0:C000"),
        ("tcp6", "0" * 16 + "FFFF00006702A8C0:01BD", "0" * 16 + "FFFF00003202A8C0:C000"),
    ],
)
def test_names_the_computer_behind_a_file_share(tool, tmp_path, table, local, remote):
    (tmp_path / "net").mkdir()
    (tmp_path / "7/fd").mkdir(parents=True)
    (tmp_path / "7/comm").write_text("smbd\n")
    (tmp_path / "7/fd/9").symlink_to("socket:[7777]")
    (tmp_path / "net" / table).write_text(f"head\n 4: {local} {remote} 01 0:0 0:0 0 0 0 7777 1\n")
    assert tool.share_clients(str(tmp_path)) == {7: "192.168.2.50"}


def test_lists_changes_by_folder(tool, tmp_path):
    for name in ("a/one", "a/two", "b/c/three"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    folders, seen, complete = tool.changed_folders([str(tmp_path)], time.time() - 60)
    assert complete
    assert seen == 6
    assert folders[str(tmp_path / "a")][2] == 2
    assert folders[str(tmp_path / "b/c")][1] == "three"
    assert tool.changed_folders([str(tmp_path)], time.time() + 60)[0] == {}
    clock = iter(range(0, 100000, 1000))
    assert not tool.changed_folders([str(tmp_path)], 0, now=lambda: next(clock))[2]


def test_reads_events_and_closes_their_files(tool, tmp_path):
    target = tmp_path / "probe"
    target.write_text("x")
    number = os.open(target, os.O_RDONLY)
    reader, writer = os.pipe()
    size = tool.EVENT.size
    os.write(
        writer,
        tool.EVENT.pack(size, 3, 0, size, tool.FAN_OPEN | tool.FAN_MODIFY, number, 42)
        + tool.EVENT.pack(size, 3, 0, size, tool.FAN_Q_OVERFLOW, -1, 0),
    )
    events = tool.read_events(reader)
    assert events[0] == (42, True, str(target))
    assert "zu viele" in events[1][2]
    with pytest.raises(OSError):
        os.fstat(number)
    os.set_blocking(reader, False)
    assert tool.read_events(reader) == []
    os.close(reader)
    os.close(writer)


def test_report_shows_what_happened_before_the_disks_woke(tool):
    start = 1_800_000_000
    notes = tool.Notes({"sda": (5, 7)}, start)
    notes.names[NO_PID] = "smbd"
    notes.clients[NO_PID] = "192.168.2.50"
    notes.add_event(start + 100, NO_PID, True, "/old")
    notes.add_event(start + 880, NO_PID, False, "/data")
    notes.add_event(start + 880, NO_PID, True, "/data/.probe")
    notes.add_counters(start + 901, {"sda": (5, 7)})
    notes.add_counters(start + 902, {"sda": (6, 9)})
    notes.add_counters(start + 903, {"sda": (6, 10)})
    report = notes.report(start + 1000)
    assert "1 x benutzt" in report
    assert "nach 15:02 min Ruhe: sda(1R/2W)\n   smbd fuer 192.168.2.50 schreibt /data/.probe" in report
    assert "oeffnet /data  [1 x]" in report
    assert "schreibt /old" not in report
    assert "     1  smbd fuer 192.168.2.50: /old" in report


def test_background_work_writes_one_report(tool, tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "REPORT", str(tmp_path / "report.txt"))
    monkeypatch.setattr(tool.signal, "signal", lambda *_: None)
    monkeypatch.setattr(tool, "shares", lambda: ["", "--- Verbundene Freigaben"])
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("x")
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    tool.run(reader, [str(data)], 0, ["Selbsttest: in Ordnung"])
    report = (tmp_path / "report.txt").read_text()
    for text in ("Selbsttest", "Verbundene", "letzte 12 Stunden", "0 x benutzt", "waehrend der Messung"):
        assert text in report
    assert report.endswith(tool.END + "\n")
    os.close(writer)
    tool.run(None, [str(data)], 0, ["Selbsttest: NICHT in Ordnung"])
    assert "benutzt" not in (tmp_path / "report.txt").read_text()


def test_runs_on_an_old_python():
    source = SCRIPT.read_text()
    tree = ast.parse(source, feature_version=(3, 7))
    assert not any(isinstance(node, (ast.JoinedStr, ast.NamedExpr)) for node in ast.walk(tree))
    assert not any(word in source for word in ("os.remove", "unlink(", "rmtree"))
