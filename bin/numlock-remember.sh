#!/usr/bin/env bash
# Remember NumLock state across logins (Windows-style).
# Invoked on session end (logout, GUI reboot, or CLI reboot) by numlock-save.service;
# KWin re-applies [Keyboard] NumLock from kcminputrc on next session start
# (0 = force on, 1 = force off, 2 = keep as-is).
set -u
command -v kwriteconfig6 >/dev/null 2>&1 || exit 0

state=2
found=0
for led in /sys/class/leds/input*::numlock/brightness; do
    [ -r "$led" ] || continue
    val=$(cat "$led" 2>/dev/null) || continue
    found=1
    case "$val" in
        0|"") ;;
        *) state=0; break ;;
    esac
done
# LEDs readable but all off -> state=1; nothing readable -> keep 2
[ "$found" = "1" ] && [ "$state" = "2" ] && state=1

kwriteconfig6 --file kcminputrc --group Keyboard --key NumLock "$state"
