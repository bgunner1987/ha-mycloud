#!/usr/bin/env python3
"""Name the program and the file behind disk accesses on a WD My Cloud NAS.

Run it on the NAS over SSH as root:

    python3 nas_file_watch.py [minutes]    default 65

After a short self-test it goes to the background. There it first lists what changed on
the disks lately, which takes a few minutes and wakes the disks. Then it watches with
fanotify which program opens or writes which file. The report shows, for every time the
disks were accessed after a rest, what happened right before. At the end it lists the
changes of that time, because fanotify does not see deleted, renamed or touched files.

It changes no setting and writes only its report and its process number to /tmp, which is
in RAM. The report can contain file names, but no file contents.

My Cloud OS 5 has an old Python, so this file avoids f-strings and other new syntax.
"""

import os
import platform
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import time

REPORT = "/tmp/mycloud_wer_weckt.txt"
PID_FILE = "/tmp/mycloud_wer_weckt.pid"
END = "==================== Ende des Berichts ===================="
REST = 60  # seconds without access that count as a rest
BEFORE = 45  # the kernel writes changes to the disks up to about 35 s later
SLOT = 5  # seconds that are counted together
MAX_NOTES = 20000
MAX_SCAN_SECONDS = 300

FAN_MODIFY = 0x2
FAN_CLOSE_WRITE = 0x8
FAN_OPEN = 0x20
FAN_Q_OVERFLOW = 0x4000
FAN_ONDIR = 0x40000000
FAN_MARK_ADD_MOUNT = 0x1 | 0x10
AT_FDCWD = -100
EVENT = struct.Struct("=IBBHQii")


def clock(seconds):
    """Return the time of day."""
    return time.strftime("%H:%M:%S", time.localtime(seconds))


def read(path):
    """Return the text of a small file, or an empty text."""
    try:
        with open(path, errors="replace") as file:
            return file.read()
    except OSError:
        return ""


def disk_mounts(mounts):
    """Return [folder, options] for everything mounted from the disks."""
    found = []
    for line in mounts.splitlines():
        device, folder, _, options = line.split(" ")[:4]
        if re.match(r"/dev/(md|sd[a-z]|mapper/|dm-)", device):
            found.append((folder.replace("\\040", " "), options))
    return found


def disk_counters(diskstats):
    """Return {disk: (reads, writes)} since the start of the NAS."""
    counters = {}
    for line in diskstats.splitlines():
        parts = line.split()
        if len(parts) > 7 and re.match(r"sd[a-z]$", parts[2]):
            counters[parts[2]] = (int(parts[3]), int(parts[7]))
    return counters


def share_clients(proc="/proc"):
    """Return {process number: address} for the file shares."""
    remote = {}
    for table in ("tcp", "tcp6"):
        for line in read(proc + "/net/" + table).splitlines()[1:]:
            parts = line.split()
            if len(parts) > 9 and parts[3] == "01" and parts[1][-5:] in (":01BD", ":008B"):
                address = bytes.fromhex(parts[2].split(":")[0][-8:])
                remote["socket:[" + parts[9] + "]"] = socket.inet_ntoa(address[::-1])
    clients = {}
    for pid in filter(str.isdigit, os.listdir(proc)):
        if read(proc + "/" + pid + "/comm").strip() != "smbd":
            continue
        try:
            for number in os.listdir(proc + "/" + pid + "/fd"):
                target = os.readlink(proc + "/" + pid + "/fd/" + number)
                if target in remote:
                    clients[int(pid)] = remote[target]
        except OSError:
            continue
    return clients


def changed_folders(roots, since, now=time.time, limit=MAX_SCAN_SECONDS):
    """Return {folder: [newest change, name, changes]}, the entries seen, and if all were."""
    started = now()
    folders, seen, waiting = {}, 0, list(roots)
    devices = {root: os.lstat(root).st_dev for root in roots}
    while waiting:
        folder = waiting.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            seen += 1
            is_new = info.st_dev in devices.values() and entry.path not in devices
            if is_new and entry.is_dir(follow_symlinks=False):
                waiting.append(entry.path)
            if info.st_ctime >= since:
                newest = folders.setdefault(folder, [0, "", 0])
                newest[2] += 1
                if info.st_ctime > newest[0]:
                    newest[:2] = [info.st_ctime, entry.name]
        if now() - started > limit:
            return folders, seen, False
    return folders, seen, True


def open_watch(folders):
    """Start fanotify for the given mounts and return its file descriptor."""
    import ctypes  # not at the top: a small Python may lack it

    libc = ctypes.CDLL(None, use_errno=True)
    libc.fanotify_mark.argtypes = [
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint64,
        ctypes.c_int,
        ctypes.c_char_p,
    ]
    flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_LARGEFILE", 0)
    watch = libc.fanotify_init(0x1 | 0x2, flags)  # close on exec, do not block
    if watch < 0:
        raise OSError(ctypes.get_errno(), "fanotify_init: " + os.strerror(ctypes.get_errno()))
    mask = FAN_OPEN | FAN_MODIFY | FAN_CLOSE_WRITE | FAN_ONDIR
    for folder in folders:
        if libc.fanotify_mark(watch, FAN_MARK_ADD_MOUNT, mask, AT_FDCWD, os.fsencode(folder)):
            raise OSError(ctypes.get_errno(), "fanotify_mark: " + os.strerror(ctypes.get_errno()))
    return watch


def read_events(watch):
    """Return the waiting events as (process number, writes, path)."""
    try:
        data = os.read(watch, 65536)
    except (BlockingIOError, InterruptedError):
        return []
    events, position = [], 0
    while position + EVENT.size <= len(data):
        length, _, _, _, mask, number, pid = EVENT.unpack_from(data, position)
        position += max(length, EVENT.size)
        if number < 0:
            if mask & FAN_Q_OVERFLOW:
                events.append((0, False, "(zu viele Zugriffe, einige fehlen)"))
            continue
        try:
            path = os.readlink("/proc/self/fd/%d" % number)
        except OSError:
            path = "?"
        finally:
            os.close(number)
        events.append((pid, bool(mask & (FAN_MODIFY | FAN_CLOSE_WRITE)), path))
    return events


class Notes:
    """Collects who used which file, and when the disks were accessed."""

    def __init__(self, counters, start):
        """Start with the present counters."""
        self.start = start
        self.slots = {}
        self.size = 0
        self.counters = counters
        self.accesses = []
        self.names = {}
        self.clients = {}

    def program(self, pid):
        """Return the name of a program, with the address for a file share."""
        name = read("/proc/%d/comm" % pid).strip() if pid else ""
        name = self.names[pid] = name or self.names.get(pid, "beendetes Programm")
        return name + (" fuer " + self.clients[pid] if pid in self.clients else "")

    def add_event(self, now, pid, writes, path):
        """Count one event."""
        slot = self.slots.setdefault(int(now / SLOT) * SLOT, {})
        key = (self.program(pid), writes, path)
        if key not in slot:
            if self.size >= MAX_NOTES or len(slot) >= 60:
                key = ("weitere Zugriffe", False, "")
            self.size += key not in slot
        slot[key] = slot.get(key, 0) + 1

    def add_counters(self, now, counters):
        """Remember an access if a counter went up."""
        texts = []
        for disk in sorted(counters):
            old = self.counters.get(disk, counters[disk])
            reads, writes = counters[disk][0] - old[0], counters[disk][1] - old[1]
            if reads or writes:
                texts.append("%s(%dR/%dW)" % (disk, reads, writes))
        self.counters = counters
        if texts:
            self.accesses.append((now, " ".join(texts)))

    def before(self, moment):
        """Return the lines for what happened right before an access."""
        found = {}
        for slot in sorted(self.slots):
            if moment - BEFORE <= slot <= moment + SLOT:
                for key, count in self.slots[slot].items():
                    found[key] = found.get(key, 0) + count
        # Writes first: they are what reaches the disks later.
        ordered = sorted(found.items(), key=lambda item: (not item[0][1], item[0]))
        lines = [
            "   %s %s %s  [%d x]" % (name, "schreibt" if writes else "oeffnet", path, count)
            for (name, writes, path), count in ordered[:10]
        ]
        if len(ordered) > 10:
            lines.append("   ... und %d weitere" % (len(ordered) - 10))
        return lines or ["   keine geoeffnete Datei gesehen"]

    def report(self, end):
        """Return the report."""
        lines = [
            "================ MyCloud: Wer weckt die Platten? ================",
            "Von %s bis %s (Uhr der NAS)" % (clock(self.start), clock(end)),
        ]
        wakes, last = [], self.start
        for moment, text in self.accesses:
            if moment - last >= REST:
                wakes.append((moment, moment - last, text))
            last = moment
        lines.append(
            "Die Platten wurden nach mindestens einer Minute Ruhe %d x benutzt." % len(wakes)
        )
        if len(wakes) > 45:
            lines.append("Hier stehen die letzten 45.")
        for moment, rest, text in wakes[-45:]:
            lines.append("")
            lines.append("%s  nach %d:%02d min Ruhe: %s" % (clock(moment), rest // 60, rest % 60, text))
            lines.extend(self.before(moment))
        often = {}
        for slot in self.slots.values():
            for name, writes, path in slot:
                if writes:
                    often[(name, path)] = often.get((name, path), 0) + 1
        lines += ["", "--- Am haeufigsten beschrieben (Anzahl Abschnitte von %d Sekunden)" % SLOT]
        for (name, path), count in sorted(often.items(), key=lambda item: -item[1])[:15]:
            lines.append("%6d  %s: %s" % (count, name, path))
        if not often:
            lines.append("nichts")
        return "\n".join(lines) + "\n"


def observe(watch, seconds, notes, stopped, clients=share_clients):
    """Collect events until the time is up or `stopped` has an entry."""
    end, next_clients = time.time() + seconds, 0
    while not stopped and time.time() < end:
        if time.time() >= next_clients:
            notes.clients.update(clients())
            next_clients = time.time() + 60
        ready = select.select([watch], [], [], 1)[0]
        if ready:
            for pid, writes, path in read_events(watch):
                if pid != os.getpid():
                    notes.add_event(time.time(), pid, writes, path)
        notes.add_counters(time.time(), disk_counters(read("/proc/diskstats")))


def self_test(watch, folder):
    """Return True if opening a folder on the disks shows up."""
    read_events(watch)
    os.close(os.open(folder, os.O_RDONLY))
    if not select.select([watch], [], [], 2)[0]:
        return False
    return any(pid == os.getpid() for pid, _, _ in read_events(watch))


def shares():
    """Return the lines for which computer uses which share."""
    found = []
    for option, title in (("-S", "Verbundene Freigaben"), ("-L", "Offene Dateien")):
        try:
            done = subprocess.run(
                ["smbstatus", option],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        lines = [line for line in done.stdout.decode(errors="replace").splitlines() if line.strip()]
        found += ["", "--- " + title] + [line[:170] for line in lines[:25]]
    return found


def changes(folders, title, since):
    """Return the lines for the folders with the latest changes."""
    changed, seen, complete = changed_folders(folders, since)
    lines = ["", "--- " + title]
    for folder, (moment, name, count) in sorted(changed.items(), key=lambda item: -item[1][0])[:30]:
        more = "  (+%d weitere im Ordner)" % (count - 1) if count > 1 else ""
        lines.append("%s  %s/%s%s" % (clock(moment), folder, name, more))
    if not changed:
        lines.append("nichts")
    lines.append("(%d Eintraege angesehen%s)" % (seen, "" if complete else ", dann war die Zeit um"))
    return lines


def write_report(lines):
    """Replace the report."""
    with open(REPORT, "w", errors="replace") as file:
        file.write("\n".join(lines) + "\n")


def run(watch, folders, seconds, head):
    """Do the work in the background."""
    stopped = []
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: stopped.append(True))
    running = ["", "Die Messung laeuft noch, bitte spaeter noch einmal nachsehen."]
    try:
        head = head + shares()
        write_report(head + running)
        head += changes(folders, "Zuletzt geaendert, letzte 12 Stunden", time.time() - 12 * 3600)
        if watch is None:
            write_report(head)
            return
        write_report(head + running)
        read_events(watch)
        notes = Notes(disk_counters(read("/proc/diskstats")), time.time())
        observe(watch, seconds, notes, stopped)
        report = ["", notes.report(time.time()).rstrip("\n")]
        os.close(watch)
        if not stopped:
            report += changes(folders, "Geaendert waehrend der Messung", notes.start)
        write_report(head + report + [END])
    except Exception as error:  # noqa: BLE001 - the report is the only way to tell the person
        write_report([*head, "", "Die Messung ist abgebrochen: %r" % error])


def main(arguments):
    """Test what is possible here, then go to the background."""
    if arguments and not arguments[0].isdigit():
        print("Aufruf: python3 nas_file_watch.py [Minuten]")
        return 2
    minutes = int(arguments[0]) if arguments else 65
    old = read(PID_FILE).strip()
    if old.isdigit() and os.path.basename(sys.argv[0]) in read("/proc/%s/cmdline" % old):
        print("Es laeuft schon eine Messung. Beenden:   kill " + old)
        return 1
    mounts = disk_mounts(read("/proc/mounts"))
    folders = [folder for folder, _ in mounts]
    if not folders:
        print("Keine Platten gefunden, Abbruch.")
        return 1
    tracing = "ja" if "tracefs" in read("/proc/filesystems") else "nein"
    head = ["Python %s, Kernel %s, tracefs %s" % (platform.python_version(), platform.release(), tracing)]
    head += ["Platte: %s  %s" % (folder, options[:110]) for folder, options in mounts]
    watch = None
    try:
        watch = open_watch(folders)
        if not self_test(watch, folders[0]):
            raise OSError("eigener Zugriff nicht gesehen")
        head.append("Selbsttest: in Ordnung, Zugriffe auf Dateien sind sichtbar.")
    except (OSError, AttributeError, ImportError) as error:
        watch = None
        head.append("Selbsttest: NICHT in Ordnung (%s)." % error)
    print("\n".join(head), flush=True)
    write_report(head)
    child = os.fork()
    if not child:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for number in (0, 1, 2):
            os.dup2(null, number)
        run(watch, folders, minutes * 60, head)
        os._exit(0)
    with open(PID_FILE, "w") as file:
        file.write("%d\n" % child)
    print()
    if watch is None:
        print("Es wird nur nachgesehen, was sich zuletzt geaendert hat. Das dauert ein paar Minuten.")
    else:
        print("Die Messung laeuft jetzt %d Minuten im Hintergrund." % minutes)
    print("Du kannst das Fenster schliessen.")
    print("Danach anzeigen:   cat " + REPORT)
    print("Frueher beenden:   kill $(cat %s)" % PID_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
