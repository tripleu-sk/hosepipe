#!/bin/sh
# The boot progress bar under the logo, filled pixel by pixel until the display application takes over.
#
# A shell script, not Python: on the board Python needed some 13 s to start while the system booted, so the bar
# stood empty for most of the boot. Each fill level is one stored block (splash_frames.py, built by deploy.sh),
# written with a single dd, at times computed from how long the bar ran at the last boot.
# The display application announces its first frame by creating the takeover flag; the bar then stops and stores
# its running time for the next boot.
set -u

state_directory=${STATE_DIRECTORY:-/var/lib/hosepipe-splash}
frames=$state_directory/frames.raw
bar_seconds_file=$state_directory/bar-seconds
flag=${HOSEPIPE_TAKEOVER_FLAG:-/run/hosepipe-display/taking-over}
framebuffer=${HOSEPIPE_FRAMEBUFFER:-/dev/fb0}
uptime_file=${HOSEPIPE_UPTIME_FILE:-/proc/uptime}
default_bar_seconds=20
max_run_centiseconds=18000
# The loop looks at the takeover flag at least this often. Every external command is a process on a slow
# single core that is busy booting: the first version started about 15 a second and used 12 s of CPU during
# the boot, which made the boot itself 16 s longer. Now a step is one dd and a sleep or two.
longest_pause=0.35

# Sets `current` to the seconds since boot in hundredths, without starting a process: /proc/uptime always has
# two decimals ("123.45"); "1$fraction - 100" reads "05" as 5, not as an octal number.
now() {
    read -r uptime _ < "$uptime_file"
    fraction=${uptime#*.}
    current=$(( ${uptime%.*} * 100 + 1$fraction - 100 ))
}

[ -r "$frames" ] || { echo "boot_bar: no bar blocks at $frames" >&2; exit 1; }
header=$(head -n 1 "$frames")
field() { printf '%s' "$header" | sed -n "s/.*\"$1\": *\([0-9]*\).*/\1/p"; }
header_bytes=$(( $(printf '%s\n' "$header" | wc -c) ))
unit=$(field unit) levels=$(field levels) block_bytes=$(field block_bytes) target=$(field target)
step_pixels=$(field step_pixels)
bar_width=$(printf '%s' "$header" | sed -n 's/.*"bar": *\[[0-9]*, *[0-9]*, *\([0-9]*\).*/\1/p')
[ -n "$unit" ] && [ -n "$bar_width" ] && [ -n "$step_pixels" ] || { echo "boot_bar: bad header in $frames" >&2; exit 1; }
header_units=$((header_bytes / unit)) block_units=$((block_bytes / unit)) target_units=$((target / unit))

expected=$(cat "$bar_seconds_file" 2>/dev/null)
expected=$(awk -v value="${expected:-x}" -v fallback=$default_bar_seconds \
    'BEGIN { if (value ~ /^[0-9]+(\.[0-9]+)?$/ && value >= 3 && value <= 600) print value; else print fallback }')

# When each pixel is due, in hundredths after the start: linear up to 90 % of the expected time, then creeping
# towards 98 % without reaching it (a slow boot still shows movement; a full bar would claim it is done).
schedule=$(awk -v E="$expected" -v W="$bar_width" 'BEGIN {
    for (p = 1; p <= W; p++) {
        f = p / W
        if (f <= 0.9) t = f * E
        else if (f < 0.98) t = 0.9 * E - 0.1 * E * log(1 - (f - 0.9) / 0.08)
        else break
        printf "%d\n", t * 100
    }
}')

took_over=0
trap 'took_over=1' TERM
now
started=$current
deadline=$((started + max_run_centiseconds))
pixel=0

# Writes fill level $1 (step_pixels per level) with one dd: the block is contiguous in the frame buffer.
write_level() {
    dd if="$frames" of="$framebuffer" bs=$unit skip=$((header_units + $1 * block_units)) seek=$target_units \
        count=$block_units conv=notrunc 2>/dev/null
}

finish() {
    if [ $took_over -eq 1 ]; then
        now
        ran=$((current - started))
        printf '%d.%02d\n' $((ran / 100)) $((ran % 100)) > "$bar_seconds_file.tmp" \
            && mv "$bar_seconds_file.tmp" "$bar_seconds_file"
    fi
    exit 0
}

# One wait per step of step_pixels: until the step is due, in pauses of at most longest_pause.
step=0
for due in $schedule ""; do
    step=$((step + 1))
    [ -n "$due" ] && [ $((step % step_pixels)) -ne 0 ] && continue
    while :; do
        [ -e "$flag" ] && took_over=1
        [ $took_over -eq 1 ] && finish
        now
        [ "$current" -ge "$deadline" ] && finish
        if [ -n "$due" ] && [ $((current - started)) -ge "$due" ]; then
            break
        fi
        left=$((due - (current - started)))
        if [ -n "$due" ] && [ "$left" -lt 10 ]; then
            sleep "0.0$left"
        elif [ -n "$due" ] && [ "$left" -lt 30 ]; then
            sleep "0.$left"
        else
            sleep $longest_pause
        fi
    done
    [ $pixel -lt $step ] || continue
    level=$((step / step_pixels))
    [ $level -lt $levels ] || continue
    write_level $level || { echo "boot_bar: cannot write $framebuffer" >&2; exit 1; }
    pixel=$step
done
