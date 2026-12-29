#!/usr/bin/env python3
"""
legion_display — Display Dim/Restore, DPMS, HPD, EDID Fallback & PowerDevil Policy Engine
Target Device: Lenovo Legion Pro 7 16IAX10H (Type 83F5, KDE Plasma 6 Wayland)

Pure Python standard-library state machines and parsers (zero external dependencies):
- PowerDevil powerdevilrc display timeout parser (AC / Battery / LowBattery)
- External display dimming & post-wake rollback-healing controller (ExternalDimController)
  * Blocks dimming whenever screens are already in DPMS Off, off-idle, S3 sleep/resume, or reprobing
  * Defers post-wake restore until the connector pin-release grace window completes
  * Retains a bounded post-restore guard (30s) so late HPD blinks, EDID re-handshakes, or
    PowerDevil restarts that reload stale kwinoutputconfig brightness are healed without ever
    overwriting manual user brightness adjustments
- Dynamic, resolution-agnostic EDID & KWin mode-table fallback detector
- PowerDevil DDC/CI restart circuit breaker (max 1 retry, 600s cooldown)
- DRM external disconnect / PowerDevil backlight-rebind deferral policy
- kscreen-doctor -o & kwinoutputconfig.json health parser
"""

import json
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
DISPLAY_DIM_STATE_PATH = os.path.join(_RUNTIME_DIR, f"legion-display-dim-{os.getuid()}.json")
RECENT_RESTORE_TTL_S = 30.0
DDCCI_CIRCUIT_BREAKER_COOLDOWN_S = 600.0


def parse_powerdevil_display_timeouts(rc_text: Optional[str], profile: str) -> Tuple[int, int]:
    """
    Parses KDE Plasma 6 ~/.config/powerdevilrc for the active PowerDevil profile
    ('AC', 'Battery', or 'LowBattery') and returns (dim_timeout_sec, turnoff_timeout_sec),
    where 0 indicates the corresponding idle action is disabled.
    """
    dim_en = True
    off_en = True
    if profile == "AC":
        dim_sec, off_sec = 300, 600
    elif profile == "LowBattery":
        dim_sec, off_sec = 60, 120
    else:
        dim_sec, off_sec = 120, 300

    if not rc_text:
        return dim_sec, off_sec

    section_target = f"[{profile}][Display]"
    sec_lines: List[str] = []
    active_bucket: Optional[List[str]] = None
    for raw in rc_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("["):
            active_bucket = sec_lines if line == section_target else None
        elif active_bucket is not None:
            active_bucket.append(line)

    for line in sec_lines:
        k, sep, v = line.partition("=")
        if not sep:
            continue
        k = k.strip()
        v = v.strip()
        if k == "DimDisplayWhenIdle":
            dim_en = v.lower() == "true"
        elif k == "DimDisplayIdleTimeoutSec":
            try:
                dim_sec = int(v)
            except ValueError:
                pass
        elif k == "TurnOffDisplayWhenIdle":
            off_en = v.lower() == "true"
        elif k == "TurnOffDisplayIdleTimeoutSec":
            try:
                off_sec = int(v)
            except ValueError:
                pass

    return (max(0, dim_sec) if dim_en else 0), (max(0, off_sec) if off_en else 0)


def brightness_tolerance(max_brightness: int) -> int:
    """Computes readback convergence tolerance (1% of scale, minimum 100 on 10000-scale or 1 on small scales)."""
    if max_brightness >= 1000:
        return max(100, int(max_brightness * 0.01))
    return max(1, int(max_brightness * 0.02))


def compute_dim_target(cur_brightness: int, max_brightness: int) -> Optional[int]:
    """
    Computes the dimmed brightness target (30% of current, floor 15% of max).
    Returns None if the display is already dim enough (within 5% of target) or scale is invalid.
    """
    if max_brightness <= 0:
        return None
    target = max(int(max_brightness * 0.15), int(cur_brightness * 0.30))
    if cur_brightness > target + int(max_brightness * 0.05):
        return target
    return None


class ExternalDimController:
    """
    Pure, deterministic state machine for external display idle dimming and wake restoration.

    State invariants:
      - Never dims while screens are already DPMS Off, off-idle, in S3 sleep/resume, or reprobing.
      - Never restores while dim-idle, asleep, reprobing, or inside the post-wake connector-settle
        grace window (prevents writing to a dying pre-unplug handle and prematurely clearing saved state).
      - After confirming a restore, keeps a bounded 30s rollback-heal entry (`recent_restores`) so
        late HPD re-handshakes or PowerDevil restarts that reload dimmed brightness from
        kwinoutputconfig.json are healed automatically, while manual user brightness changes are respected.
    """

    def __init__(self, recent_ttl_s: float = RECENT_RESTORE_TTL_S):
        self.recent_ttl_s = recent_ttl_s
        self.saved: Dict[str, Tuple[int, int]] = {}
        self.recent_restores: Dict[str, Tuple[int, int, float]] = {}

    def prune_expired(self, now_mono: float) -> None:
        expired = [lbl for lbl, (_orig, _dim, exp) in self.recent_restores.items() if exp <= now_mono]
        for lbl in expired:
            del self.recent_restores[lbl]

    def has_pending_work(self, now_mono: float) -> bool:
        self.prune_expired(now_mono)
        return bool(self.saved or self.recent_restores)

    def can_dim_now(
        self,
        *,
        dpms_all_off: bool,
        is_off_idle: bool,
        in_s3_sleep: bool,
        in_s3_resume_window: bool,
        is_reprobing: bool,
        powerdevil_inhibited: bool,
        external_connected: bool,
    ) -> bool:
        return not (
            dpms_all_off
            or is_off_idle
            or in_s3_sleep
            or in_s3_resume_window
            or is_reprobing
            or powerdevil_inhibited
            or not external_connected
            or bool(self.saved)
        )

    def can_restore_now(
        self,
        *,
        is_dim_idle: bool,
        dpms_all_off: bool,
        is_off_idle: bool,
        in_s3_sleep: bool,
        is_reprobing: bool,
        now_mono: float,
        post_wake_grace_until: float,
    ) -> bool:
        if is_dim_idle or dpms_all_off or is_off_idle or in_s3_sleep or is_reprobing:
            return False
        if now_mono < post_wake_grace_until:
            return False
        return True

    def compute_dim_actions(
        self,
        *,
        displays: List[Tuple[str, str, int, int]],
        dpms_all_off: bool,
        is_off_idle: bool,
        in_s3_sleep: bool,
        in_s3_resume_window: bool,
        is_reprobing: bool,
        powerdevil_inhibited: bool,
        external_connected: bool,
    ) -> List[Tuple[str, str, int, int]]:
        """
        Evaluates whether external displays should be dimmed now.
        Records saved (orig_br, target_br) per label and returns [(obj_name, label, orig_br, target_br)].
        """
        if not displays or not self.can_dim_now(
            dpms_all_off=dpms_all_off,
            is_off_idle=is_off_idle,
            in_s3_sleep=in_s3_sleep,
            in_s3_resume_window=in_s3_resume_window,
            is_reprobing=is_reprobing,
            powerdevil_inhibited=powerdevil_inhibited,
            external_connected=external_connected,
        ):
            return []

        actions: List[Tuple[str, str, int, int]] = []
        for obj_name, label, br, mx in displays:
            target = compute_dim_target(br, mx)
            if target is not None:
                self.saved[label] = (br, target)
                self.recent_restores.pop(label, None)
                actions.append((obj_name, label, br, target))
        return actions

    def plan_restore_actions(
        self,
        displays: List[Tuple[str, str, int, int]],
        *,
        now_mono: float,
        target_dbus_name: str = "",
    ) -> List[Dict[str, Any]]:
        """
        Computes restore actions for both active `saved` entries and bounded `recent_restores`
        rollback-heal entries. Respects manual user brightness changes on `recent_restores`.
        """
        self.prune_expired(now_mono)
        if not displays:
            return []

        actions: List[Dict[str, Any]] = []
        saved_snapshot = list(self.saved.items())
        used_objs: Set[str] = set()
        unmatched_saved: List[Tuple[str, int, int]] = []

        def _handle_match(label: str, orig_br: int, dimmed_br: int, match: Tuple[str, str, int, int]) -> None:
            obj_name, _lbl, cur_br, mx = match
            used_objs.add(obj_name)
            tol = brightness_tolerance(mx)
            if abs(cur_br - orig_br) <= tol:
                del self.saved[label]
                self.recent_restores[label] = (orig_br, dimmed_br, now_mono + self.recent_ttl_s)
            else:
                actions.append(
                    {
                        "kind": "saved",
                        "obj_name": obj_name,
                        "label": label,
                        "orig_br": orig_br,
                        "dimmed_br": dimmed_br,
                        "cur_br": cur_br,
                        "tolerance": tol,
                    }
                )

        for label, (orig_br, dimmed_br) in saved_snapshot:
            match = next((d for d in displays if d[1] == label), None)
            if match is not None:
                _handle_match(label, orig_br, dimmed_br, match)
            else:
                unmatched_saved.append((label, orig_br, dimmed_br))

        if len(unmatched_saved) == 1:
            label, orig_br, dimmed_br = unmatched_saved[0]
            remaining = [d for d in displays if d[0] not in used_objs]
            match = next((d for d in remaining if target_dbus_name and d[0] == target_dbus_name), None)
            if match is None and len(remaining) == 1:
                match = remaining[0]
            if match is not None:
                _handle_match(label, orig_br, dimmed_br, match)

        for label, (orig_br, dimmed_br, _exp) in list(self.recent_restores.items()):
            if label in self.saved:
                continue
            match = next((d for d in displays if d[1] == label), None)
            if match is None:
                continue
            obj_name, _lbl, cur_br, mx = match
            tol = brightness_tolerance(mx)
            if abs(cur_br - dimmed_br) <= tol:
                actions.append(
                    {
                        "kind": "rollback_heal",
                        "obj_name": obj_name,
                        "label": label,
                        "orig_br": orig_br,
                        "dimmed_br": dimmed_br,
                        "cur_br": cur_br,
                        "tolerance": tol,
                    }
                )
            elif abs(cur_br - orig_br) > tol:
                # User manually adjusted brightness away from both dimmed and original values.
                del self.recent_restores[label]

        return actions

    def confirm_restore(
        self,
        label: str,
        *,
        verified_br: Optional[int],
        orig_br: int,
        dimmed_br: int,
        tolerance: int,
        is_reprobing: bool,
        now_mono: float,
    ) -> bool:
        """
        Finalizes a restore attempt only after readback confirms convergence and no EDID reprobe
        started mid-flight. Moves `saved[label]` into `recent_restores[label]` for rollback protection.
        """
        if is_reprobing or verified_br is None:
            return False
        if abs(verified_br - orig_br) > tolerance:
            return False
        self.saved.pop(label, None)
        self.recent_restores[label] = (orig_br, dimmed_br, now_mono + self.recent_ttl_s)
        return True

    def export_persistent_entries(self, now_mono: float) -> Dict[str, List[int]]:
        """Exports active `saved` and non-expired `recent_restores` as {label: [orig_br, dimmed_br]}."""
        self.prune_expired(now_mono)
        out: Dict[str, List[int]] = {}
        for lbl, (orig_br, dimmed_br, _exp) in self.recent_restores.items():
            out[lbl] = [orig_br, dimmed_br]
        for lbl, (orig_br, dimmed_br) in self.saved.items():
            out[lbl] = [orig_br, dimmed_br]
        return out

    def import_persistent_entries(self, raw: Any, now_mono: float) -> int:
        """
        Imports persisted dim entries after a daemon restart into `recent_restores` (rollback-heal
        only, never overwriting manual brightness adjustments). Returns count of loaded entries.
        """
        if not isinstance(raw, dict):
            return 0
        loaded = 0
        for lbl, pair in raw.items():
            if not isinstance(lbl, str) or not lbl:
                continue
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            orig_br, dimmed_br = pair[0], pair[1]
            if isinstance(orig_br, bool) or isinstance(dimmed_br, bool):
                continue
            if not isinstance(orig_br, int) or not isinstance(dimmed_br, int):
                continue
            if orig_br <= dimmed_br or dimmed_br < 0:
                continue
            self.recent_restores[lbl] = (orig_br, dimmed_br, now_mono + self.recent_ttl_s)
            loaded += 1
        return loaded


def write_display_dim_state(entries: Dict[str, List[int]]) -> None:
    """Atomically persists active external dim state in XDG_RUNTIME_DIR (tmpfs)."""
    try:
        if not entries:
            if os.path.exists(DISPLAY_DIM_STATE_PATH):
                os.unlink(DISPLAY_DIM_STATE_PATH)
            return
        os.makedirs(os.path.dirname(DISPLAY_DIM_STATE_PATH), exist_ok=True)
        tmp_path = f"{DISPLAY_DIM_STATE_PATH}.tmp"
        with open(tmp_path, "w") as f:
            json.dump(entries, f)
        os.replace(tmp_path, DISPLAY_DIM_STATE_PATH)
    except OSError:
        pass


def read_display_dim_state() -> Dict[str, List[int]]:
    """Reads persisted external dim state from XDG_RUNTIME_DIR (tmpfs), returning {} if absent/invalid."""
    if not os.path.isfile(DISPLAY_DIM_STATE_PATH):
        return {}
    try:
        with open(DISPLAY_DIM_STATE_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def evaluate_edid_fallback(
    *,
    name: str,
    is_sleeping_or_idle: bool,
    is_reprobing: bool,
    pinned_entry: Optional[Tuple[int, bool]],
    edid_len: int,
    sysfs_max_w: int,
    wl_width: int,
    kwin_max_w: int,
    kwin_no_edid: bool,
) -> Dict[str, Any]:
    """
    Dynamic, resolution-agnostic EDID & KWin mode-table fallback detector.
    Triggers an off->detect reprobe only on objective hardware/compositor anomalies:
      1. EDID disappeared during sleep (edid_len == 0 when EDID existed pre-sleep)
      2. KWin mode table is stale relative to kernel progressive modes (0 < kwin_max_w < sysfs_max_w)
      3. Active width dropped below pre-sleep active width (0 < wl_width < prev_w)
      4. KWin bound a phantom no-EDID UUID despite valid kernel EDID (>= 128B)
    """
    if is_sleeping_or_idle or is_reprobing or not name or name.startswith("eDP"):
        return {"should_reprobe": False, "reasons": []}

    prev_w = pinned_entry[0] if pinned_entry is not None else None
    prev_had_edid = pinned_entry[1] if pinned_entry is not None else True
    edid_lost = edid_len == 0 and prev_had_edid
    kwin_stale = edid_len >= 128 and 0 < kwin_max_w < sysfs_max_w
    res_dropped = prev_w is not None and 0 < wl_width < prev_w
    kwin_phantom_uuid = edid_len >= 128 and kwin_no_edid

    reasons: List[str] = []
    if edid_lost:
        reasons.append(f"edid=0B, sysfs_max={sysfs_max_w}px")
    if kwin_stale:
        reasons.append(f"kwin_max={kwin_max_w}px < sysfs_max={sysfs_max_w}px")
    if res_dropped:
        reasons.append(f"active={wl_width}px < pre_sleep={prev_w}px")
    if kwin_phantom_uuid:
        reasons.append(f"kwin_uuid_missing_edid (sysfs_edid={edid_len}B)")

    return {"should_reprobe": bool(reasons), "reasons": reasons}


def evaluate_ddcci_circuit_breaker(
    *,
    has_healthy_ext: bool,
    ext_displays_present: bool,
    should_check: bool,
    already_attempted: bool,
    last_restart_ts: float,
    now_mono: float,
    cooldown_sec: float = DDCCI_CIRCUIT_BREAKER_COOLDOWN_S,
) -> Dict[str, Any]:
    """
    Evaluates whether plasma-powerdevil may be restarted to re-enumerate a missing external display
    on org.kde.ScreenBrightness, enforcing max 1 retry per episode and >= 600s cooldown.
    """
    if not has_healthy_ext or ext_displays_present or not should_check:
        return {"action": "skip", "remaining_sec": 0}

    elapsed = now_mono - last_restart_ts if last_restart_ts > 0.0 else cooldown_sec
    if already_attempted:
        rem = max(0, int(cooldown_sec - elapsed))
        return {"action": "open_exhausted", "remaining_sec": rem}
    if elapsed < cooldown_sec:
        rem = max(0, int(cooldown_sec - elapsed))
        return {"action": "open_cooldown", "remaining_sec": rem}
    return {"action": "restart", "remaining_sec": 0}


def evaluate_drm_disconnect_policy(
    *,
    force: bool,
    is_reprobing: bool,
    has_authoritative_dpms: bool,
    is_sleeping_or_idle: bool,
    sysfs_display_sleeping: bool,
    in_s3_resume_window: bool,
    session_locked: bool,
    in_wake_settle_window: bool,
) -> Dict[str, Any]:
    """
    Computes the action for an external display DRM disconnect event:
      - Defers during EDID reprobe, DPMS sleep, S3 resume window, or lockscreen.
      - Uses 4.5s settle delay during post-wake settle window vs 2.5s for normal hot-unplug.
    """
    if not force and is_reprobing:
        return {"action": "defer_reprobing", "enforce_dpms_off": False, "delay_sec": 0.0}

    display_asleep = is_sleeping_or_idle if has_authoritative_dpms else (is_sleeping_or_idle or sysfs_display_sleeping)
    if not force and (display_asleep or in_s3_resume_window or session_locked):
        return {"action": "defer_asleep", "enforce_dpms_off": is_sleeping_or_idle, "delay_sec": 0.0}

    delay = 4.5 if in_wake_settle_window else 2.5
    return {"action": "schedule_rebind", "enforce_dpms_off": False, "delay_sec": delay}


def parse_kscreen_output_health(kscreen_text: str, kwin_cfg_data: Any) -> Tuple[Set[str], Dict[str, int]]:
    """
    Parses `kscreen-doctor -o` output and `~/.config/kwinoutputconfig.json` data, returning:
      - no_edid_conns: external connector names bound to a phantom no-EDID KWin UUID
      - stuck_dimmed_conns: {output_name: dimming_pct} for enabled outputs with 0 < dimming < 100
    """
    no_edid: Set[str] = set()
    stuck_dimmed: Dict[str, int] = {}
    if not kscreen_text:
        return no_edid, stuck_dimmed

    active_uuids: Dict[str, str] = {}
    cur_out: Optional[str] = None
    enabled_out: Optional[str] = None
    for raw_line in kscreen_text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw_line).strip()
        m = re.match(r"^Output:\s+\d+\s+(\S+)\s+([0-9a-fA-F-]{8,})$", line)
        if m:
            cur_out = m.group(1)
            enabled_out = None
            if not cur_out.startswith("eDP"):
                active_uuids[cur_out] = m.group(2)
        elif line == "enabled":
            enabled_out = cur_out
        elif line == "disabled":
            enabled_out = None
        elif enabled_out is not None:
            dm = re.search(r"Brightness control:.*dimming to (\d+)%", line)
            if dm:
                pct = int(dm.group(1))
                if 0 < pct < 100:
                    stuck_dimmed[enabled_out] = pct

    if isinstance(kwin_cfg_data, list):
        uuid_meta: Dict[str, Dict[str, Any]] = {}
        for blk in kwin_cfg_data:
            if isinstance(blk, dict) and blk.get("name") == "outputs":
                data_list = blk.get("data")
                if isinstance(data_list, list):
                    for item in data_list:
                        if isinstance(item, dict):
                            uid = item.get("uuid")
                            if isinstance(uid, str):
                                uuid_meta[uid] = item
        for cname, uid in active_uuids.items():
            meta = uuid_meta.get(uid)
            if meta is not None and not meta.get("edidHash") and not meta.get("edidIdentifier"):
                no_edid.add(cname)

    return no_edid, stuck_dimmed
