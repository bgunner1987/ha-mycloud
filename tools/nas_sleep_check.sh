#!/bin/sh
# Finds out what keeps the disks of a WD My Cloud NAS awake.
#
# Run it on the NAS over SSH:
#   sh nas_sleep_check.sh [minutes]               watch and print the report (default 60)
#   sh nas_sleep_check.sh 480 hintergrund         keep running after logout
# Ctrl+C ends it early and still prints the report.
#
# The script only reads: kernel counters in /proc and /sys, the names of running
# processes and the power state of the disks. It changes no setting, stops no
# service and keeps its notes in RAM, never on the disks. The report contains no
# passwords, no file names and no public IP addresses.
#
# My Cloud OS 5 ships BusyBox 1.30. Its awk takes "name (" for a function call,
# so never put a bracket after a variable name when joining text.

MINUTES=${1:-60}
case $MINUTES in ''|*[!0-9]*) echo "Aufruf: sh nas_sleep_check.sh [Minuten] [hintergrund]"; exit 2;; esac
SECONDS_TOTAL=${MYCLOUD_CHECK_SECONDS:-$((MINUTES * 60))}
PROC=${MYCLOUD_CHECK_PROC:-/proc}          # replaced in tests
SYS=${MYCLOUD_CHECK_SYS:-/sys}             # replaced in tests
export LC_ALL=C
PATH=$PATH:/usr/sbin:/sbin:/usr/local/sbin:/usr/bin:/bin

# --- internal disks ----------------------------------------------------------
DISKS=
for name in $(awk '$3 ~ /^sd[a-z]$/ {print $3}' "$PROC/diskstats"); do
    case $(readlink "$SYS/block/$name" 2>/dev/null) in *usb*) continue;; esac
    DISKS="$DISKS $name"
done
DISKS=${DISKS# }
[ -n "$DISKS" ] || { echo "Keine internen Festplatten (sdX) gefunden."; exit 1; }

# --- a notes folder that is not on the disks ---------------------------------
mount_source() {   # prints "device type" of the file system that holds $1
    awk -v p="$1" '{ m = $2; if (m == "/" || p == m || index(p, m "/") == 1)
        if (length(m) >= best) { best = length(m); r = $1 " " $3 } } END { print r }' "$PROC/mounts"
}
BASE=
for dir in ${MYCLOUD_CHECK_DIR:-/tmp /dev/shm /run /var/run}; do
    [ -d "$dir" ] && [ -w "$dir" ] || continue
    case $(mount_source "$dir") in /dev/sd*|/dev/md*|/dev/mapper/*|/dev/dm-*) continue;; esac
    BASE=$dir
    break
done
[ -n "$BASE" ] || { echo "Kein Ordner im Arbeitsspeicher gefunden, Abbruch (sonst wuerde das Script selbst die Platten wecken)."; exit 1; }
REPORT=$BASE/mycloud_sleep_report.txt
PIDFILE=$BASE/mycloud_sleep_check.pid

# --- background mode ---------------------------------------------------------
if [ "$2" = hintergrund ]; then
    [ -f "$0" ] || { echo "Dafuer muss das Script als Datei auf der NAS liegen."; exit 2; }
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
        echo "Es laeuft schon eine Messung."; exit 1
    fi
    echo "Die Messung laeuft noch, bitte spaeter noch einmal nachsehen." > "$REPORT"
    ( trap '' HUP; MYCLOUD_CHECK_BACKGROUND=1 exec sh "$0" "$MINUTES" < /dev/null > /dev/null 2>&1 ) &
    echo $! > "$PIDFILE"
    echo "Die Messung laeuft jetzt $MINUTES Minuten im Hintergrund. Du kannst das Fenster schliessen."
    echo "Danach anzeigen:           cat $REPORT"
    echo "Frueher beenden (Bericht folgt nach ein paar Sekunden):  kill \$(cat $PIDFILE)"
    exit 0
fi

WORK=$BASE/mycloud_sleep_check.$$
mkdir -m 700 "$WORK" || exit 1
# Logging out sends HUP. BusyBox forgets that it was ignored before exec, so say it again.
if [ -n "$MYCLOUD_CHECK_BACKGROUND" ]; then trap '' HUP; ENDING="INT TERM"; else ENDING="INT TERM HUP"; fi
trap 'rm -rf "$WORK"; exit 130' $ENDING

# --- helpers -----------------------------------------------------------------
SMARTCTL=$(command -v smartctl 2>/dev/null)
HDPARM=$(command -v hdparm 2>/dev/null)

power_state() {   # asks without waking; the same query as the integration
    for name in $DISKS; do
        if [ -n "$SMARTCTL" ]; then
            answer=$("$SMARTCTL" -d sat -n standby,3 "/dev/$name" 2>&1 | sed -n 's/^Device is in \(.*\) mode.*/\1/p')
        elif [ -n "$HDPARM" ]; then
            answer=$("$HDPARM" -C "/dev/$name" 2>&1 | sed -n 's/.*drive state is: *//p')
        else
            answer="nicht_abfragbar"
        fi
        printf '%s=%s ' "$name" "$(echo "${answer:-unklar}" | tr ' ' '_')"
    done
}

# Partitions that hold swap space, also behind a RAID device
swap_partitions() {
    awk 'NR > 1 { sub(/.*\//, "", $1); print $1 }' "$PROC/swaps" 2>/dev/null | while read -r device; do
        case $device in
            md*) sed -n "s/^$device :[^\[]*raid[0-9]* //p" "$PROC/mdstat" 2>/dev/null | sed 's/\[[0-9]*\]//g; s/([A-Z])//g';;
            *) echo "$device";;
        esac
    done | tr -s ' \n' ' ' | sed 's/ $//'
}

OWN_IP=; OWN_PORT=
if [ -n "$SSH_CONNECTION" ]; then
    OWN_IP=$(echo "$SSH_CONNECTION" | cut -d' ' -f1); OWN_IP=${OWN_IP#::ffff:}
    OWN_PORT=$(echo "$SSH_CONNECTION" | cut -d' ' -f2)
fi

# One line: uptime|disk counters|connections without SSH|SSH clients|pages swapped in
# Counters: name=reads,sectors read,writes,sectors written;...
sample() {
    awk -v proc="$PROC" -v own_ip="$OWN_IP" -v own_port="$OWN_PORT" '
    function hex(s,  i, n) {
        n = 0; s = toupper(s)
        for (i = 1; i <= length(s); i++) n = n * 16 + index("0123456789ABCDEF", substr(s, i, 1)) - 1
        return n
    }
    function address(h,  t) {
        t = h
        if (length(h) == 32) {
            if (substr(h, 1, 24) != "0000000000000000FFFF0000") return "IPv6"
            t = substr(h, 25)
        }
        return hex(substr(t, 7, 2)) "." hex(substr(t, 5, 2)) "." hex(substr(t, 3, 2)) "." hex(substr(t, 1, 2))
    }
    function connections(file,  line, f, l, r, ip, port, key) {
        while ((getline line < file) > 0) {
            split(line, f, " ")
            if (f[4] != "01") continue
            split(f[2], l, ":"); split(f[3], r, ":")
            ip = address(r[1]); port = hex(l[2])
            if (ip ~ /^127\./ || (ip == own_ip && hex(r[2]) == own_port)) continue
            if (ip != "IPv6" && ip !~ /^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)/) ip = "Internet"
            if (port >= 32768 && port != 32400) port = "ausgehend"
            key = port ":" ip
            if (key in seen) continue
            seen[key] = 1
            if (port == 22) ssh = ssh " " ip
            else { if (list != "") list = list ","; list = list key }
        }
        close(file)
    }
    BEGIN {
        file = proc "/uptime"; getline line < file; split(line, f, " "); up = f[1]
        file = proc "/diskstats"
        while ((getline line < file) > 0) {
            split(line, f, " ")
            if (f[3] ~ /^sd[a-z][0-9]*$/) { if (io != "") io = io ";"; io = io f[3] "=" f[4] "," f[6] "," f[8] "," f[10] }
        }
        connections(proc "/net/tcp"); connections(proc "/net/tcp6")
        file = proc "/vmstat"; swapin = 0
        while ((getline line < file) > 0) { split(line, f, " "); if (f[1] == "pswpin") { swapin = f[2]; break } }
        print up "|" io "|" list "|" ssh "|" swapin
    }'
}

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
        }' "$WORK/fd" "$PROC/net/tcp" "$PROC/net/tcp6" 2>/dev/null > "$WORK/share"
}

# "pid name bytes-read bytes-written major-faults" for every process but our own.
# A major fault means the process had to wait for memory pages from a disk or flash.
processes() {
    share_clients
    awk -v proc="$PROC" -v own="$$" -v share="$WORK/share" 'BEGIN {
        while ((getline line < share) > 0) { split(line, f, " "); client[f[1]] = f[2] }
        for (i = 1; i < ARGC; i++) {
            line = ""
            if ((getline line < ARGV[i]) <= 0) continue
            close(ARGV[i])
            pid = line; sub(/ .*/, "", pid)
            name = line; sub(/^[^(]*\(/, "", name); sub(/\)[^)]*$/, "", name); gsub(/ /, "_", name)
            sub(/.*\) /, "", line); split(line, f, " ")
            if (pid == own || f[2] == own || name ~ /^(awk|sleep|smartctl)$/) continue
            r = w = 0; file = ARGV[i]; sub(/stat$/, "io", file)
            while ((getline line < file) > 0) {
                split(line, g, " ")
                if (g[1] == "read_bytes:") r = g[2]
                if (g[1] == "write_bytes:") w = g[2]
            }
            close(file)
            if (pid in client) name = name "@" client[pid]
            print pid, name, r, w, f[10]
        }
    }' "$PROC"/[0-9]*/stat 2>/dev/null
}

# Adds what every process did since the last look to proc.sum, and to the notes
# as the possible cause if $1 is the time of a disk access that ended a rest.
compare_processes() {
    processes > "$WORK/proc.new"
    awk -v event="$1" -v notes="$WORK/notes" 'NR == FNR { r[$1 $2] = $3; w[$1 $2] = $4; m[$1 $2] = $5; next }
        { k = $1 $2; dr = $3 - r[k]; dw = $4 - w[k]; dm = $5 - m[k]
          if (dr + dw + dm <= 0) next
          print $2, dr, dw, dm
          if (event != "") print "E|" event "|" $2 "|" dr "|" dw "|" dm >> notes }' \
        "$WORK/proc.old" "$WORK/proc.new" >> "$WORK/proc.sum"
    mv "$WORK/proc.new" "$WORK/proc.old"
    # Keep the running total short, it lives in RAM.
    awk '{ r[$1] += $2; w[$1] += $3; m[$1] += $4 } END { for (p in r) print p, r[p], w[p], m[p] }' "$WORK/proc.sum" > "$WORK/proc.new"
    mv "$WORK/proc.new" "$WORK/proc.sum"
}

counters() { sample | cut -d'|' -f2; }

# --- report ------------------------------------------------------------------
finish() {
    trap '' INT TERM HUP
    printf 'S|%s|%s\n' "${up:-0}" "$(power_state)" >> "$WORK/notes"
    {
        echo
        echo "================ MyCloud Schlaf-Check, Bericht ================"
        cat "$WORK/system"
        awk -F'|' -v disks="$DISKS" -v clock="$CLOCK" -v swap=" $SWAP " -v first="${first:-0}" -v last="${up:-0}" \
            -v samples="$samples" -v nearssh="$near_ssh" '
        function hms(t,  s) { s = int(clock + t - first) % 86400; return sprintf("%02d:%02d:%02d", s / 3600, (s % 3600) / 60, s % 60) }
        function mins(s) { return sprintf("%d:%02d min", s / 60, s % 60) }
        function label(port) {
            if (port == 80 || port == 443) return "Web/API"
            if (port == 445 || port == 139) return "Windows-Freigabe"
            if (port == 2049) return "NFS"
            if (port == 548) return "Mac-Freigabe"
            if (port == 9000) return "Medienserver"
            return port == "ausgehend" ? "ausgehend" : "Port " port
        }
        function sleeping(state) { return state ~ /^(STANDBY|SLEEP|standby|sleeping)/ }
        function process(name) { sub(/@/, " fuer ", name); return name == "init" ? "init (kurze, schon beendete Programme)" : name }
        BEGIN { d = split(disks, disk, " "); for (k = 1; k <= d; k++) { lastio[disk[k]] = first; since[disk[k]] = first }; quiet = first }
        $1 == "S" {
            m = split($3, item, " ")
            for (k = 1; k <= m; k++) {
                split(item[k], a, "="); name = a[1]
                if (sleeping(state[name])) asleep[name] += $2 - since[name]
                since[name] = $2; state[name] = a[2]
            }
            next
        }
        $1 == "C" {   # the set of connections changed
            for (key in open) spent[key] += $2 - openat
            for (key in open) delete open[key]
            openat = $2; m = split($3, a, ","); for (k = 1; k <= m; k++) if (a[k] != "") { open[a[k]] = 1; spent[a[k]] += 0 }
            next
        }
        $1 == "W" { polls++; poll[polls] = $2; next }
        $1 == "E" { c = ++causes[$2]; cause[$2, c] = $3; cr[$2, c] = $4; cw[$2, c] = $5; cf[$2, c] = $6; next }
        $1 == "I" {   # disk counters changed: time, counters, seconds since SSH, since web, swapped in
            n++; touched = ""; any = 0; slept = 0
            for (k = 1; k <= d; k++) if (sleeping(state[disk[k]])) slept = 1
            m = split($3, item, ";")
            for (k = 1; k <= m; k++) {
                split(item[k], a, "="); split(a[2], v, ","); name = a[1]
                if (name in lr) {
                    dr = v[1] - lr[name]; dw = v[3] - lw[name]
                    if (dr + dw > 0) {
                        reads[name] += dr; writes[name] += dw; rs[name] += v[2] - lrs[name]; ws[name] += v[4] - lws[name]
                        if (name in lastio) {
                            busy[name]++; any = 1; gap = $2 - lastio[name]
                            if (gap > longest[name]) longest[name] = gap
                            lastio[name] = $2
                        } else touched = touched " " name "(" dr "R/" dw "W" (index(swap, " " name " ") ? ", Auslagerung" : "") ")"
                    }
                } else names[++nn] = name
                lr[name] = v[1]; lrs[name] = v[2]; lw[name] = v[3]; lws[name] = v[4]
            }
            if (n > 1 && any) {
                hits++; if ($4 <= 3) hitssh++
                if ($5 <= 35) hitweb++
                for (k = 1; k <= polls; k++) if ($2 >= poll[k] && $2 - poll[k] <= 35) followed[k] = 1
                if ($2 - quiet >= 60) {
                    events++; when[events] = $2; rest[events] = $2 - quiet; what[events] = touched; woke[events] = slept
                    web[events] = $5; pages[events] = $6 - swapin
                }
                quiet = $2
            }
            swapin = $6
        }
        END {
            total = last - first
            if (total < 1) { print "\nZu kurz gelaufen, keine Messwerte."; exit }
            print "\n--- Beobachtung"
            print "Dauer " mins(total) ", von " hms(first) " bis " hms(last) " (Uhr der NAS), " samples " Messpunkte"
            print "\n--- Schlaf und Zugriffe je Platte"
            for (k = 1; k <= d; k++) {
                name = disk[k]; gap = last - lastio[name]; if (gap > longest[name]) longest[name] = gap
                printf "%s: %d %% der Zeit geschlafen, jetzt %s, laengste Ruhepause %s, Zugriffe in %d Sekunden\n", name, 100 * asleep[name] / total, state[name], mins(longest[name]), busy[name]
                pr = 0
                for (q = 1; q <= nn; q++) { p = names[q]
                    if (p != name && index(p, name) == 1) { pr += reads[p]
                        if (reads[p] + writes[p] > 0) printf "   %-6s %6d x gelesen (%d KB), %6d x geschrieben (%d KB)%s\n", p, reads[p], rs[p] / 2, writes[p], ws[p] / 2, (index(swap, " " p " ") ? "  <- Auslagerungsspeicher" : "") } }
                if (reads[name] - pr > 0) printf "   direkt %6d x gelesen, an den Partitionen vorbei (z. B. Geraete-Abfrage durch udev/blkid)\n", reads[name] - pr
            }
            print "\n--- Was beendete eine Ruhepause (ab 60 s Ruhe, die letzten 40)"
            if (!events) print "keine"
            for (e = (events > 40 ? events - 39 : 1); e <= events; e++) {
                print hms(when[e]) "  nach " mins(rest[e]) " Ruhe" (woke[e] ? ", Platte GEWECKT" : "") ":" what[e]
                if (pages[e] > 0) print "          " pages[e] " Speicherseite(n) aus der Auslagerung zurueckgeholt"
                if (web[e] <= 35) print "          Web/API-Verbindung " int(web[e]) " s davor"
                for (c = 1; c <= causes[when[e]] && c <= 8; c++) {
                    text = ""
                    if (cr[when[e], c] > 0) text = text ", " int(cr[when[e], c] / 1024) " KB gelesen"
                    if (cw[when[e], c] > 0) text = text ", " int(cw[when[e], c] / 1024) " KB geschrieben"
                    if (cf[when[e], c] > 0) text = text ", " cf[when[e], c] " x auf Speicher gewartet"
                    print "          " process(cause[when[e], c]) ":" substr(text, 2)
                }
            }
            print "\n--- Hat Home Assistant etwas damit zu tun?"
            for (k = 1; k <= polls; k++) if (followed[k]) touchedpolls++
            printf "Web/API-Abrufe: %d, davon mit Plattenzugriff in den naechsten 35 s: %d\n", polls, touchedpolls
            if (hits) printf "Zugriffe bis 3 s nach einer SSH-Verbindung: %d %%, reiner Zufall waere %d %%\n", 100 * hitssh / hits, 100 * nearssh / samples
            text = ""; for (k = (polls > 30 ? polls - 29 : 1); k <= polls; k++) text = text " " hms(poll[k])
            if (polls) print "Zeiten der Abrufe:" text
            print "\n--- Verbindungen zur NAS (ohne SSH)"
            for (key in open) spent[key] += last - openat
            c = 0; for (key in spent) { split(key, a, ":"); printf "%6d s  %s  %s\n", spent[key], label(a[1]), a[2]; c++ }
            if (!c) print "keine"
        }' "$WORK/notes"
        echo "SSH von:$(sort -u "$WORK/ssh" 2>/dev/null | tr '\n' ' ' | sed 's/  */ /g')"
        echo
        echo "--- Programme mit den meisten Zugriffen (alle Speicher, auch der interne Flash)"
        sort -k3,3nr "$WORK/proc.sum" 2>/dev/null | awk '$2 + $3 > 0 && c < 12 { c++; printf "%10d KB geschrieben %10d KB gelesen  %s\n", $3 / 1024, $2 / 1024, $1 } END { if (!c) print "keine" }'
        echo
        echo "--- Programme, die am oeftesten auf Speicher warten mussten"
        sort -k4,4nr "$WORK/proc.sum" 2>/dev/null | awk '$4 > 0 && c < 12 { c++; printf "%6d x  %s\n", $4, $1 } END { if (!c) print "keine" }'
        echo "==================== Ende des Berichts ===================="
    } > "$WORK/report" 2>&1
    mv "$WORK/report" "$REPORT"
    cat "$REPORT"
    echo "Der Bericht liegt bis zum Neustart der NAS auch in $REPORT"
    rm -rf "$WORK"
    [ "$(cat "$PIDFILE" 2>/dev/null)" = "$$" ] && rm -f "$PIDFILE"
    exit 0
}

# --- system overview ---------------------------------------------------------
SWAP=$(swap_partitions)
echo "MyCloud Schlaf-Check: beobachtet $DISKS fuer $MINUTES Minuten. Es wird nichts veraendert."
echo "Fenster offen lassen. Strg+C beendet frueher und zeigt trotzdem den Bericht."
{
    echo "--- System"
    echo "Kernel $(uname -r), laeuft seit $(awk '{printf "%.1f Tagen", $1 / 86400}' "$PROC/uptime")"
    echo "smartctl: ${SMARTCTL:-fehlt}   hdparm: ${HDPARM:-fehlt}   udev: $(cat "$PROC"/[0-9]*/comm 2>/dev/null | grep -q udevd && echo laeuft || echo 'laeuft nicht')"
    echo "Als root angemeldet: $([ "$(id -u)" = 0 ] && echo ja || echo nein)"
    echo "Verzoegertes Schreiben: $(cat "$PROC/sys/vm/dirty_expire_centisecs" 2>/dev/null)/$(cat "$PROC/sys/vm/dirty_writeback_centisecs" 2>/dev/null) Hundertstelsekunden"
    for dir in /tmp /var/log /var/run "$HOME"; do
        [ -d "$dir" ] && echo "Ordner $dir liegt auf: $(mount_source "$(cd "$dir" && pwd -P)")"
    done
    echo "Energie-Einstellungen der NAS:"
    for file in /etc/NAS_CFG/config.xml /usr/local/config/config.xml; do
        [ -r "$file" ] && grep -iE '<[a-z_]*(hibernat|turn_off_time|standby|hdd_sleep|drive_sleep)[a-z_]*>[^<]{0,20}<' "$file" | sed 's/^[[:space:]]*/   /' | sort -u && break
    done
    echo "Arbeitsspeicher:"
    awk '/^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ { printf "   %s %d MB\n", $1, $2 / 1024 }' "$PROC/meminfo"
    echo "   Auslagerung liegt auf: ${SWAP:-keine Auslagerung}, swappiness $(cat "$PROC/sys/vm/swappiness" 2>/dev/null)"
    echo "   Am staerksten ausgelagert:"
    awk '/^Name:/ { name = $2 } /^VmSwap:/ && $2 > 1023 { print $2, name }' "$PROC"/[0-9]*/status |
        sort -rn | head -8 | awk '{ printf "   %6d MB  %s\n", $1 / 1024, $2 }'
    echo "Zeitplaene (cron):"
    cat /var/spool/cron/crontabs/root /etc/crontab 2>/dev/null | grep -v '^[[:space:]]*#' | grep . | cut -c1-110 | sed 's/^/   /' | head -40
    echo "Laufende Programme:"
    # Kernel threads belong to process 2. Never read cmdline here: that can fetch
    # memory of a sleeping program from swap and so wake a disk.
    cat "$PROC"/[0-9]*/stat 2>/dev/null | awk '{ line = $0; sub(/.*\) /, "", line); split(line, f, " ")
        name = $0; sub(/^[^(]*\(/, "", name); sub(/\)[^)]*$/, "", name)
        if (f[2] != 2 && $1 != 2) print name }' | sort -u | awk '{ if (length(line $0) > 95) { print "  " line; line = "" } line = line " " $0 } END { print "  " line }'
} > "$WORK/system" 2>/dev/null

problem=$(sample 2>&1)
case $problem in
    *"|${DISKS%% *}="*) ;;
    *)  echo "Die Messung funktioniert auf dieser NAS nicht, Abbruch. Bitte diese Zeilen schicken:"
        printf '%s\n' "$problem" | head -5; busybox 2>&1 | head -1
        rm -rf "$WORK"; exit 1;;
esac

echo "Selbsttest: Loest die Schlaf-Abfrage der Integration selbst Zugriffe aus? (etwa 30 s)"
idle=0; asked=0; round=0
while [ $round -lt "${MYCLOUD_CHECK_ROUNDS:-5}" ]; do
    before=$(counters); sleep 3; after=$(counters)
    [ "$before" != "$after" ] && idle=$((idle + 1))
    before=$(counters); power_state > "$WORK/state"; sleep 3; after=$(counters)
    [ "$before" != "$after" ] && asked=$((asked + 1))
    round=$((round + 1))
done
{
    echo
    echo "--- Selbsttest der Schlaf-Abfrage"
    echo "Zugriffe in $idle von $round Pausen ohne Abfrage, in $asked von $round Pausen mit Abfrage"
    echo "Zustand am Anfang: $(cat "$WORK/state" 2>/dev/null)"
} >> "$WORK/system"

# --- observation -------------------------------------------------------------
# Only changes are written down, so a whole night needs little RAM.
CLOCK=$(date +%H:%M:%S | awk -F: '{print $1 * 3600 + $2 * 60 + $3}')
processes > "$WORK/proc.old"; : > "$WORK/proc.sum"; : > "$WORK/notes"; : > "$WORK/ssh"
first=; up=; samples=0; near_ssh=0; last_io=; last_conns=none; last_state=; last_ssh=-9999; last_web=-9999
event=; web_open=
trap finish $ENDING
echo "Beobachtung laeuft ..."
while :; do
    line=$(sample)
    up=${line%%|*}; up=${up%%.*}; rest=${line#*|}
    io=${rest%%|*}; rest=${rest#*|}
    conns=${rest%%|*}; rest=${rest#*|}
    ssh=${rest%%|*}; swapin=${rest#*|}
    if [ -z "$first" ]; then
        first=$up; quiet_since=$up; last_note=$up; last_look=$up; last_query=$((up - 30))
        last_io=$io; printf 'I|%s|%s|9999|9999|%s\n' "$up" "$io" "$swapin" >> "$WORK/notes"
    fi
    samples=$((samples + 1))
    if [ -n "$ssh" ]; then
        last_ssh=$up
        case $known_ssh in *"$ssh"*) ;; *) known_ssh="$known_ssh$ssh "; echo "$ssh" >> "$WORK/ssh";; esac
    fi
    [ $((up - last_ssh)) -le 3 ] && near_ssh=$((near_ssh + 1))
    if [ "$conns" != "$last_conns" ]; then
        last_conns=$conns; printf 'C|%s|%s\n' "$up" "$conns" >> "$WORK/notes"
    fi
    case ,$conns in
        *,80:*|*,443:*)
            [ $((up - last_web)) -gt 20 ] && printf 'W|%s\n' "$up" >> "$WORK/notes"
            last_web=$up;;
    esac
    if [ "$io" != "$last_io" ]; then
        printf 'I|%s|%s|%s|%s|%s\n' "$up" "$io" $((up - last_ssh)) $((up - last_web)) "$swapin" >> "$WORK/notes"
        # Look for the cause two seconds later, when it had time to show up.
        [ $((up - quiet_since)) -ge 60 ] && [ -z "$event" ] && event=$up
        last_io=$io; quiet_since=$up
    fi
    if [ -n "$event" ] && [ $((up - event)) -ge 2 ]; then
        compare_processes "$event"; event=; last_look=$up
    elif [ -z "$event" ] && [ $((up - last_look)) -ge 60 ]; then
        compare_processes ""; last_look=$up
    fi
    if [ $((up - last_query)) -ge 30 ] && [ -z "$event" ]; then
        last_query=$up; state=$(power_state)
        if [ "$state" != "$last_state" ]; then
            last_state=$state; printf 'S|%s|%s\n' "$up" "$state" >> "$WORK/notes"
        fi
    fi
    if [ $((up - last_note)) -ge 300 ]; then
        last_note=$up
        echo "  $(((up - first) / 60)) von $MINUTES Minuten, seit $((up - quiet_since)) s kein Plattenzugriff"
    fi
    [ $((up - first)) -ge "$SECONDS_TOTAL" ] && break
    sleep 1
done
finish
