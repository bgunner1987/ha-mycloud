#!/bin/sh
# Names the program and the file behind every access to the disks of a WD My Cloud NAS.
#
# Run it on the NAS over SSH as root:
#   sh nas_who_wakes.sh [minutes]        default 65; runs in the background
#   sh nas_who_wakes.sh test             only checks that the kernel log works here
# It prints how to read the report and how to end it early. Before it starts, it reads
# one block from a disk and looks for that read in the kernel log. It also counts the
# accesses in /proc/diskstats, so that an empty report means that there were none.
#
# It switches on the kernel's own access log (vm.block_dump) and restores the old
# value at the end; a restart of the NAS also resets it. Nothing else is changed and
# nothing is deleted. Notes stay in RAM and are emptied at the end. The report can
# contain file names, but no file contents.
#
# My Cloud OS 5 ships BusyBox 1.30. Its awk takes "name (" for a function call,
# so never put a bracket after a variable name when joining text.

MINUTES=${1:-65}; ONLY_TEST=
[ "$MINUTES" = test ] && { ONLY_TEST=1; MINUTES=0; }
case $MINUTES in ''|*[!0-9]*) echo "Aufruf: sh nas_who_wakes.sh [Minuten|test]"; exit 2;; esac
PROC=${MYCLOUD_CHECK_PROC:-/proc}          # replaced in tests
KMSG=${MYCLOUD_CHECK_KMSG:-/dev/kmsg}      # replaced in tests
SECONDS_TOTAL=${MYCLOUD_CHECK_SECONDS:-$((MINUTES * 60))}
SWITCH=$PROC/sys/vm/block_dump
export LC_ALL=C
PATH=$PATH:/usr/sbin:/sbin:/usr/local/sbin:/usr/bin:/bin

if [ ! -w "$SWITCH" ] || [ ! -r "$KMSG" ]; then
    echo "Diese Messung geht hier nicht: kein Root-Zugang, oder der Kernel kann es nicht."
    exit 1
fi

BASE=
for dir in ${MYCLOUD_CHECK_DIR:-/tmp /dev/shm /run}; do   # must be RAM, not a disk
    [ -d "$dir" ] && [ -w "$dir" ] || continue
    type=$(awk -v p="$dir" '{ m = $2; if (m == "/" || p == m || index(p, m "/") == 1)
        if (length(m) >= best) { best = length(m); r = $3 } } END { print r }' "$PROC/mounts")
    [ "$type" = tmpfs ] && { BASE=$dir; break; }
done
[ -n "$BASE" ] || { echo "Kein Ordner im Arbeitsspeicher gefunden, Abbruch."; exit 1; }
REPORT=$BASE/mycloud_wer_weckt.txt
WORK=$BASE/mycloud_wer_weckt.d
mkdir -p -m 700 "$WORK" || exit 1

OLD=$(cat "$SWITCH")

# Which file share process serves which computer: "pid ip"
share_clients() {
    for file in "$PROC"/[0-9]*/comm; do
        read -r name < "$file" || continue
        [ "$name" = smbd ] || continue
        pid=${file%/comm}
        ls -l "$pid/fd" | sed -n "s|.*socket:\[\([0-9]*\)\].*|F ${pid##*/} \1|p"
    done 2>/dev/null > "$WORK/fd"
    awk 'function hex(s,  i, n) {
            n = 0; for (i = 1; i <= length(s); i++) n = n * 16 + index("0123456789ABCDEF", substr(s, i, 1)) - 1
            return n
        }
        $1 == "F" { pid[$3] = $2; next }
        $4 == "01" && ($10 in pid) && $2 ~ /:(01BD|008B)$/ {
            split($3, r, ":"); h = r[1]; if (length(h) == 32) h = substr(h, 25)
            print pid[$10], hex(substr(h, 7, 2)) "." hex(substr(h, 5, 2)) "." hex(substr(h, 3, 2)) "." hex(substr(h, 1, 2))
        }' "$WORK/fd" "$PROC/net/tcp" "$PROC/net/tcp6" 2>/dev/null >> "$WORK/share"
}

# Copies what is in the kernel log now. The read never ends by itself, so end it, with
# KILL because it ignores TERM when this runs in finish.
kernel_log() {
    cat "$KMSG" > "$WORK/log" 2> "$WORK/error" &
    reader=$!
    sleep 1
    kill -9 $reader 2>/dev/null
    wait $reader 2>/dev/null
}

# Keeps new lines about the disks in the notes and prints "last-number new-lines"
collect() {
    awk -v last="$last" -v notes="$WORK/notes" '
    /^[0-9]+,[0-9]+,[0-9]+/ {
        split($0, h, ","); if (h[2] + 0 <= last + 0) next
        last = h[2]; new++; text = substr($0, index($0, ";") + 1)
        if (text ~ /\([0-9]+\): (READ|WRITE) block [0-9]+ on +(md|sd[a-z])/ || text ~ /\([0-9]+\): dirtied inode .* on +(md|sd[a-z])[0-9]*$/)
            print int(h[3] / 1000000) "|" text >> notes
    }
    END { print last, new + 0 }' "$WORK/log"
}

# "disk reads writes" since the start of the NAS, counted by the kernel for every access
disk_counters() {
    awk '$3 ~ /^sd[a-z]$/ { print $3, $4, $8 }' "$PROC/diskstats"
}

# Reads a block that is hardly in memory, and looks for that read in the kernel log
self_test() {
    trap 'echo "$OLD" > "$SWITCH"; exit 130' INT TERM HUP
    disk=$(disk_counters | awk 'NR == 1 { print $1 }')
    up=$(cut -d. -f1 "$PROC/uptime")
    echo "Selbsttest: liest einen Block von ${disk:-?}, das kann die Platte kurz wecken ..."
    echo 1 > "$SWITCH"
    for try in 1 2; do                      # twice, in case the first block was in memory
        dd if="/dev/$disk" of=/dev/null bs=4096 count=1 skip=$(((up * 97 + try * 7919) % 500000)) 2> "$WORK/report"
    done
    kernel_log
    echo "$OLD" > "$SWITCH"
    trap - INT TERM HUP
    if grep -q "([0-9]*): READ block [0-9]* on $disk" "$WORK/log"; then
        echo "Selbsttest: in Ordnung, das Protokoll zeigt Zugriffe auf die Platten."
        return 0
    fi
    echo "Selbsttest: NICHT in Ordnung, das Protokoll zeigt den Zugriff nicht. Es wurde nichts gestartet."
    echo "Bitte schick mir diese Zeilen:"
    echo "Kernel $(cat "$PROC/sys/kernel/osrelease"), printk $(cat "$PROC/sys/kernel/printk"), $(wc -l < "$WORK/log") Zeilen"
    cat "$WORK/error" "$WORK/report"
    grep -v '^ ' "$WORK/log" | tail -n 4 | cut -c1-160
    return 1
}

finish() {
    trap '' INT TERM
    echo "$OLD" > "$SWITCH"                 # first of all, whatever happens next
    kernel_log; collect > /dev/null; share_clients
    {
        echo "================ MyCloud: Wer weckt die Platten? ================"
        echo "Von $BEGIN bis $(date +%H:%M:%S) (Uhr der NAS)"
        [ "$paused" -gt 0 ] && echo "Bei starkem Betrieb wurde $paused x fuer eine Minute nicht mitgeschrieben."
        awk -v clock="$CLOCK" -v zero="$zero" '
        function hms(t,  s) { s = int(clock + t - zero + 864000) % 86400; return sprintf("%02d:%02d:%02d", s / 3600, (s % 3600) / 60, s % 60) }
        function show(  i) {
            if (!n) return
            groups++
            print "\n" hms(begin) (groups > 1 ? sprintf("  nach %d:%02d min Ruhe", rest / 60, rest % 60) : "") ", " int(end - begin) + 1 " s lang:"
            for (i = 1; i <= n && i <= 12; i++) print "   " order[i] "  [" count[order[i]] " x]"
            if (n > 12) print "   ... und " n - 12 " weitere"
            for (i = 1; i <= n; i++) delete count[order[i]]
            n = 0
        }
        FILENAME != ARGV[1] {
            t = $0; sub(/\|.*/, "", t); t += 0; text = substr($0, index($0, "|") + 1)
            if (!match(text, /\([0-9]+\): (READ|WRITE|dirtied) /)) next
            name = substr(text, 1, RSTART - 1); tail = substr(text, RSTART + 1)
            pid = tail; sub(/\).*/, "", pid); sub(/^[0-9]+\): /, "", tail)
            if (pid in client) name = name " fuer " client[pid]
            device = tail; sub(/ \([0-9]+ sectors\)$/, "", device); sub(/.* on /, "", device)
            if (tail ~ /^dirtied/) {
                sub(/^dirtied inode [0-9]+ \(/, "", tail); sub(/\) on [^ ]*$/, "", tail)
                what = name ": aendert \"" tail "\" auf " device
            } else if (tail ~ /^READ/) what = name ": liest von " device
            else what = name ": schreibt auf " device
            if (seen && t - end > 60) { show(); rest = t - end; begin = t }
            if (!seen) { seen = 1; begin = t }
            if (!(what in count)) order[++n] = what
            count[what]++; end = t; next
        }
        { client[$1] = $2 }
        END { show(); if (!groups) print "\nDas Protokoll nennt keine Zugriffe auf die Platten." }' "$WORK/share" "$WORK/notes"
        echo
        # The counters see every access. List those that the log does not explain.
        awk -v clock="$CLOCK" -v zero="$zero" -v first="$first" '
        FILENAME == ARGV[1] { t = $0; sub(/\|.*/, "", t); known[int((t - zero) / 10)] = 1; next }
        {
            total++; rel = $1 - first; b = int(rel / 10)
            if ((b - 2) in known || (b - 1) in known || b in known || (b + 1) in known) next
            s = int(clock + rel) % 86400; text = $0; sub(/^[0-9]+ /, "", text)
            line[++n] = sprintf("   %02d:%02d:%02d  ", s / 3600, (s % 3600) / 60, s % 60) text
        }
        END {
            print "Gegenprobe: Die Zaehler der Platten stiegen in " total + 0 " Abschnitten von 10 Sekunden."
            if (n) print "Davon ohne Eintrag im Protokoll: " n
            for (i = n > 30 ? n - 29 : 1; i <= n; i++) print line[i]
        }' "$WORK/notes" "$WORK/disks"
        echo "Geraete mit Windows-Freigabe: $(cut -d' ' -f2 "$WORK/share" | grep '\.' | sort -u | tr '\n' ' ')"
        echo "==================== Ende des Berichts ===================="
    } > "$WORK/report" 2>&1
    cat "$WORK/report" > "$REPORT"
    for file in log error notes disks before now fd share report pid; do : > "$WORK/$file"; done
    exit 0
}

if [ -z "$MYCLOUD_CHECK_BACKGROUND" ]; then
    [ -f "$0" ] || { echo "Dafuer muss das Script als Datei auf der NAS liegen."; exit 2; }
    if [ -s "$WORK/pid" ] && kill -0 "$(cat "$WORK/pid")" 2>/dev/null; then
        echo "Es laeuft schon eine Messung."; exit 1
    fi
    self_test || exit 1
    [ -z "$ONLY_TEST" ] || exit 0
    echo "Die Messung laeuft noch, bitte spaeter noch einmal nachsehen." > "$REPORT"
    ( trap '' HUP; MYCLOUD_CHECK_BACKGROUND=1 exec sh "$0" "$MINUTES" < /dev/null > /dev/null 2>&1 ) &
    echo $! > "$WORK/pid"
    echo "Die Messung laeuft jetzt $MINUTES Minuten im Hintergrund. Du kannst das Fenster schliessen."
    echo "Danach anzeigen:   cat $REPORT"
    echo "Frueher beenden:   kill \$(cat $WORK/pid)"
    exit 0
fi

trap '' HUP
BEGIN=$(date +%H:%M:%S)
CLOCK=$(echo "$BEGIN" | awk -F: '{print $1 * 3600 + $2 * 60 + $3}')
echo "pid ip" > "$WORK/share"; : > "$WORK/notes"; : > "$WORK/disks"; paused=0; pause=0; polls=0; last=0

# The kernel log has its own clock. A line of our own tells where it stands now.
MARK="mycloud_wer_weckt $$"
echo "$MARK" > "$KMSG" 2>/dev/null
kernel_log
set -- $(awk -v mark="$MARK" '/^[0-9]+,[0-9]+,[0-9]+/ { split($0, h, ","); n = h[2]; if (index($0, mark)) t = int(h[3] / 1000000) }
    END { print n + 0, t }' "$WORK/log")
first=$(cut -d. -f1 "$PROC/uptime")
last=${1:-0}; zero=${2:-$first}
share_clients
disk_counters > "$WORK/before"
trap finish INT TERM
echo 1 > "$SWITCH"

while :; do
    sleep 9
    kernel_log
    set -- $(collect); last=$1
    if [ "${2:-0}" -gt 600 ]; then          # heavy use: do not flood the system log
        echo 0 > "$SWITCH"; pause=6; paused=$((paused + 1))
    elif [ $pause -gt 0 ]; then
        pause=$((pause - 1)); [ $pause -eq 0 ] && echo 1 > "$SWITCH"
    fi
    polls=$((polls + 1)); [ $((polls % 6)) -eq 0 ] && share_clients
    up=$(cut -d. -f1 "$PROC/uptime")
    disk_counters > "$WORK/now"
    awk -v up="$up" 'FILENAME == ARGV[1] { r[$1] = $2; w[$1] = $3; next }
        $2 != r[$1] || $3 != w[$1] { text = text " " $1 "[" $2 - r[$1] "R/" $3 - w[$1] "W]" }
        END { if (text != "") print up text }' "$WORK/before" "$WORK/now" >> "$WORK/disks"
    cat "$WORK/now" > "$WORK/before"
    [ $((up - first)) -ge "$SECONDS_TOTAL" ] && break
done
finish
