#!/bin/sh
# Finds out what keeps the disks of a WD My Cloud NAS awake.
#
# Run it on the NAS over SSH:   sh nas_sleep_check.sh [minutes]   (default 60)
# Ctrl+C ends it early and still prints the report.
#
# The script only reads: kernel counters in /proc and /sys, the names of running
# processes and the power state of the disks. It changes no setting, stops no
# service and keeps its notes in RAM, never on the disks. The report contains no
# passwords, no file names and no public IP addresses.

MINUTES=${1:-60}
case $MINUTES in ''|*[!0-9]*) echo "Aufruf: sh nas_sleep_check.sh [Minuten]"; exit 2;; esac
SECONDS_TOTAL=${MYCLOUD_CHECK_SECONDS:-$((MINUTES * 60))}
PROC=${MYCLOUD_CHECK_PROC:-/proc}          # replaced in tests
SYS=${MYCLOUD_CHECK_SYS:-/sys}             # replaced in tests
QUIET_QUERY=${MYCLOUD_CHECK_QUIET:-720}    # ask for the power state after 12 min of rest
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
WORK=
for dir in ${MYCLOUD_CHECK_DIR:-/tmp /dev/shm /run /var/run}; do
    [ -d "$dir" ] && [ -w "$dir" ] || continue
    case $(mount_source "$dir") in /dev/sd*|/dev/md*|/dev/mapper/*|/dev/dm-*) continue;; esac
    WORK=$dir/mycloud_sleep_check.$$
    REPORT=$dir/mycloud_sleep_report.txt
    break
done
[ -n "$WORK" ] || { echo "Kein Ordner im Arbeitsspeicher gefunden, Abbruch (sonst wuerde das Script selbst die Platten wecken)."; exit 1; }
mkdir -m 700 "$WORK" || exit 1
trap 'rm -rf "$WORK"; exit 130' INT TERM HUP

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
            answer="nicht abfragbar"
        fi
        printf '%s=%s ' "$name" "${answer:-unklar}"
    done
}

# BusyBox 1.30 (My Cloud OS 5) takes "name (" in awk for a function call, so never
# put a bracket after a variable name when joining text.
#
# One line: uptime|disk counters|open connections "localport:remote ip,..."
# Counters: name=reads,sectors read,writes,sectors written
OWN_IP=; OWN_PORT=
if [ -n "$SSH_CONNECTION" ]; then
    set -- $SSH_CONNECTION
    OWN_IP=$1; OWN_PORT=$2
fi
sample() {
    awk -v proc="$PROC" -v own_ip="${OWN_IP#::ffff:}" -v own_port="$OWN_PORT" '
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
            if (!(key in seen)) { seen[key] = 1; if (list != "") list = list ","; list = list key }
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
        print up "|" io "|" list
    }'
}

# "pid name bytes read bytes written" for every process
process_io() {
    awk -v proc="$PROC" 'BEGIN {
        for (i = 1; i < ARGC; i++) {
            pid = ARGV[i]; sub(/\/io$/, "", pid); sub(/.*\//, "", pid)
            r = w = 0; name = ""
            while ((getline line < ARGV[i]) > 0) {
                split(line, f, " ")
                if (f[1] == "read_bytes:") r = f[2]
                if (f[1] == "write_bytes:") w = f[2]
            }
            close(ARGV[i])
            file = proc "/" pid "/comm"; getline name < file; close(file)
            gsub(/ /, "_", name)
            if (name != "" && (r > 0 || w > 0)) print pid, name, r, w
        }
    }' "$PROC"/[0-9]*/io 2>/dev/null
}

counters() { sample | cut -d'|' -f2; }

# --- report ------------------------------------------------------------------
finish() {
    trap '' INT TERM HUP
    ENDSTATE=$(power_state)
    {
        echo
        echo "================ MyCloud Schlaf-Check, Bericht ================"
        cat "$WORK/system"
        awk -F'|' -v disks="$DISKS" -v clock="$CLOCK" -v endstate="$ENDSTATE" '
        function hms(s) { s = int(s) % 86400; return sprintf("%02d:%02d:%02d", s / 3600, (s % 3600) / 60, s % 60) }
        function mins(s) { return sprintf("%d:%02d min", s / 60, s % 60) }
        function label(port) {
            if (port == 22) return "SSH"
            if (port == 80 || port == 443) return "Web/API"
            if (port == 445 || port == 139) return "Windows-Freigabe"
            if (port == 2049) return "NFS"
            if (port == 548) return "Mac-Freigabe"
            if (port == 9000) return "Medienserver"
            return port == "ausgehend" ? "ausgehend" : "Port " port
        }
        function readable(list,  k, m, a, b, out, text) {
            m = split(list, a, ","); out = ""
            for (k = 1; k <= m; k++) { split(a[k], b, ":"); text = label(b[1]) " " b[2]
                if (index(out, text) == 0) { if (out != "") out = out ", "; out = out text } }
            return out == "" ? "keine Verbindung" : out
        }
        $1 == "P" { npower++; ptime[npower] = $2; pstate[npower] = $3; next }
        {
            n++; up[n] = $1; con[n] = $3
            # Linux writes to disk up to 30 s late, so web and file access count for 35 s.
            # The SSH probe comes every 10 s, so only a short window says anything.
            if ($3 ~ /(^|,)22:/) ssh = $1
            if ($3 ~ /(^|,)(80|443):/) web = $1
            if ($3 ~ /(^|,)(445|139|2049|548):/) share = $1
            near["ssh", n] = (ssh != "" && $1 - ssh <= 3.5)
            near["web", n] = (web != "" && $1 - web <= 35)
            near["file", n] = (share != "" && $1 - share <= 35)
            m = split($2, item, ";"); touched = ""
            for (k = 1; k <= m; k++) {
                split(item[k], a, "="); split(a[2], v, ",")
                name = a[1]
                if (n > 1 && (name in lastr)) {
                    dr = v[1] - lastr[name]; dw = v[3] - lastw[name]
                    if (dr + dw > 0) {
                        reads[name] += dr; writes[name] += dw
                        rsec[name] += v[2] - lastrs[name]; wsec[name] += v[4] - lastws[name]
                        if (name ~ /[0-9]$/) touched = touched " " name
                        else { busy[name]++; hit[n] = 1
                            if (lastio[name] == "") lastio[name] = up[1]
                            gap = up[n] - lastio[name]
                            if (gap > longest[name]) longest[name] = gap
                            lastio[name] = up[n]; touched = touched " " name "(" dr "R/" dw "W)" }
                    }
                } else if (n == 1) { names[++nn] = name }
                lastr[name] = v[1]; lastrs[name] = v[2]; lastw[name] = v[3]; lastws[name] = v[4]
            }
            what[n] = touched
            c = split($3, a, ",")
            for (k = 1; k <= c; k++) if (a[k] != "") seconds[a[k]]++
        }
        END {
            if (n < 2) { print "Zu kurz gelaufen, keine Messwerte."; exit }
            start = up[1]; total = up[n] - up[1]
            print "\n--- Beobachtung"
            print "Dauer " mins(total) ", von " hms(clock) " bis " hms(clock + total) " (Uhr der NAS), " n " Messpunkte"
            print "\n--- Zugriffe je Platte"
            d = split(disks, disk, " ")
            for (k = 1; k <= d; k++) {
                name = disk[k]
                if (lastio[name] == "") lastio[name] = start
                gap = up[n] - lastio[name]; if (gap > longest[name]) longest[name] = gap
                printf "%s: in %d Sekunden Zugriffe, laengste Ruhepause %s\n", name, busy[name], mins(longest[name])
                partr = partw = 0
                for (q = 1; q <= nn; q++) { p = names[q]
                    if (p != name && index(p, name) == 1) { partr += reads[p]; partw += writes[p]
                        if (reads[p] + writes[p] > 0) printf "   %-6s %6d x gelesen (%d KB), %6d x geschrieben (%d KB)\n", p, reads[p], rsec[p] / 2, writes[p], wsec[p] / 2 } }
                if (reads[name] - partr > 0) printf "   direkt %6d x gelesen, an den Partitionen vorbei (z. B. Geraete-Abfrage durch udev/blkid)\n", reads[name] - partr
                if (longest[name] < 660) short = short " " name
            }
            print "\n--- Was beendete eine Ruhepause (ab 60 s Ruhe, hoechstens 40 Zeilen; rechts: Verbindungen in den 35 s davor)"
            quiet = start; shown = 0
            for (i = 2; i <= n; i++) if (hit[i]) {
                gap = up[i] - quiet
                if (gap >= 60 && shown < 40) { shown++
                    list = con[i]; for (k = i - 1; k >= 1 && up[i] - up[k] <= 35; k--) if (con[k] != "") { if (list != "") list = list ","; list = list con[k] }
                    print hms(clock + up[i] - start) "  nach " mins(gap) " Ruhe:" what[i] "  | " readable(list) }
                quiet = up[i] }
            if (!shown) print "keine"
            print "\n--- Fallen Zugriffe mit Verbindungen zusammen? (SSH bis 3 s, sonst bis 35 s davor)"
            split("ssh web file", kind, " "); title["ssh"] = "SSH"; title["web"] = "Web/API"; title["file"] = "Dateifreigabe"
            for (k = 1; k <= 3; k++) { hits = all = both = 0
                for (i = 2; i <= n; i++) { x = near[kind[k], i]; all += x; if (hit[i]) { hits++; both += x } }
                if (!all) printf "%-14s nicht gesehen\n", title[kind[k]]
                else if (!hits) printf "%-14s verbunden, aber keine Plattenzugriffe\n", title[kind[k]]
                else if (all >= n - 1) printf "%-14s dauernd verbunden, daher kein Vergleich moeglich\n", title[kind[k]]
                else printf "%-14s bei %3d %% der Zugriffe, reiner Zufall waere %3d %%\n", title[kind[k]], 100 * both / hits, 100 * all / (n - 1) }
            print "\n--- Verbindungen zur NAS (Sekunden offen gesehen, ohne diese SSH-Sitzung)"
            c = 0; for (key in seconds) { split(key, b, ":"); printf "%6d s  %s  %s\n", seconds[key], label(b[1]), b[2]; c++ }
            if (!c) print "keine"
            print "\n--- Energiezustand der Platten"
            for (k = 1; k <= npower; k++) print hms(clock + ptime[k] - start) "  nach ueber " mins(quietq) " Ruhe: " pstate[k]
            print "am Ende: " endstate
            print "\n--- Kurz gesagt"
            print "WD legt Platten nach rund 10 Minuten ohne Zugriff schlafen, gezaehlt in Minuten."
            if (short != "") print "Zu kurze Ruhepausen (unter 11 Minuten):" short ". So schlafen sie nie oder nur mit Glueck ein."
            else print "Jede Platte hatte mindestens 11 Minuten Ruhe. Entscheidend ist der Energiezustand oben."
        }' quietq="$QUIET_QUERY" "$WORK/samples"
        echo
        echo "--- Prozesse mit den meisten Zugriffen (alle Speicher, auch der interne Flash)"
        if [ -s "$WORK/proc.sum" ]; then
            awk '{ r[$1] += $2; w[$1] += $3 } END { for (p in r) printf "%10d KB geschrieben %10d KB gelesen  %s\n", w[p] / 1024, r[p] / 1024, p }' "$WORK/proc.sum" | sort -rn | head -15
        elif [ -r "$PROC/self/io" ]; then echo "keine"
        else echo "vom Kernel dieser NAS nicht unterstuetzt"; fi
        echo "==================== Ende des Berichts ===================="
    } > "$REPORT"
    cat "$REPORT"
    echo "Der Bericht liegt bis zum Neustart der NAS auch in $REPORT"
    rm -rf "$WORK"
    exit 0
}

# --- system overview and self-test -------------------------------------------
echo "MyCloud Schlaf-Check: beobachtet$(printf ' %s' $DISKS) fuer $MINUTES Minuten. Es wird nichts veraendert."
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
    echo "Zaehler der Platten:"
    for name in $DISKS; do
        [ -n "$SMARTCTL" ] && "$SMARTCTL" -d sat -n standby -A "/dev/$name" 2>/dev/null |
            awk -v d="$name" '$2 ~ /^(Start_Stop_Count|Power_On_Hours|Load_Cycle_Count)$/ { out = out "  " $2 "=" $10 } END { print "   " d ":" (out == "" ? " keine Angabe (schlaeft oder nicht lesbar)" : out) }'
    done
    echo "Zeitplaene (cron):"
    cat /var/spool/cron/crontabs/root /etc/crontab 2>/dev/null | grep -v '^[[:space:]]*#' | grep . | cut -c1-110 | sed 's/^/   /' | head -40
    echo "Laufende Programme:"
    for file in "$PROC"/[0-9]*/cmdline; do
        [ -n "$(tr -d '\0' < "$file" 2>/dev/null)" ] && cat "${file%cmdline}comm" 2>/dev/null
    done | sort -u | awk '{ if (length(line $0) > 95) { print "  " line; line = "" } line = line " " $0 } END { print "  " line }'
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
trap finish INT TERM HUP
CLOCK=$(date +%H:%M:%S | awk -F: '{print $1 * 3600 + $2 * 60 + $3}')
echo "Beobachtung laeuft ..."
process_io > "$WORK/proc.old"
last_io=; first=; quiet_since=; queried=; last_proc=0; last_note=0
while :; do
    line=$(sample)
    printf '%s\n' "$line" >> "$WORK/samples"
    up=${line%%.*}; rest=${line#*|}; io=${rest%%|*}
    [ -n "$first" ] || { first=$up; quiet_since=$up; last_io=$io; last_proc=$up; last_note=$up; }
    if [ "$io" != "$last_io" ]; then
        last_io=$io; quiet_since=$up; queried=
        if [ $((up - last_proc)) -ge 10 ]; then
            last_proc=$up
            process_io > "$WORK/proc.new"
            awk 'NR == FNR { r[$1 $2] = $3; w[$1 $2] = $4; next }
                 { dr = $3 - r[$1 $2]; dw = $4 - w[$1 $2]; if (($1 $2) in r && dr + dw > 0) print $2, dr, dw }' \
                "$WORK/proc.old" "$WORK/proc.new" >> "$WORK/proc.sum"
            mv "$WORK/proc.new" "$WORK/proc.old"
        fi
    elif [ -z "$queried" ] && [ $((up - quiet_since)) -ge "$QUIET_QUERY" ]; then
        # By now the disks should sleep on their own; asking once does not wake them.
        queried=1
        printf 'P|%s|%s\n' "$up" "$(power_state)" >> "$WORK/samples"
    fi
    if [ $((up - last_note)) -ge 300 ]; then
        last_note=$up
        echo "  $(((up - first) / 60)) von $MINUTES Minuten, seit $((up - quiet_since)) s kein Plattenzugriff"
    fi
    [ $((up - first)) -ge "$SECONDS_TOTAL" ] && break
    sleep 1
done
finish
