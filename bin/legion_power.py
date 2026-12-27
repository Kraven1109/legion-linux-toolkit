#!/usr/bin/env python3
"""
legion_power — Power, Thermal, Battery, GPU GSP & Policy Engine for Lenovo Legion Linux Toolkit
Target Device: Lenovo Legion Pro 7 16IAX10H (Type 83F5, CachyOS Linux)

Pure Python standard-library state machines and hardware control primitives:
- JSONC configuration parser & numeric bounds clamping
- Mains AC & NVIDIA PCIe D3cold runtime power-state detection
- Battery conservation mode (Linux 7.x+ BAT0/charge_types & legacy conservation_mode)
- CPU MMIO RAPL PL1/PL2 synchronization & Intel TCC silicon thermal offset control
- Dynamic 200W CPU+GPU Cross-Load Governor step engine & D3cold release gating
- NVIDIA GSP/RM AC/Battery power-source synchronization (ioctls 0x2080205a / 0x2080205b)
- Two-tier GPU TGP recovery guard & Battery->AC low-power auto-promotion
- Event-driven daemon policy helpers (power transitions, VPC scancode filtering, NumLock guard)
"""

import ctypes
import fcntl
import glob
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

# --- Hardware Paths & System Nodes ---

PLATFORM_PROFILE_NODE = "/sys/firmware/acpi/platform_profile"
PLATFORM_PROFILE_CHOICES_NODE = "/sys/firmware/acpi/platform_profile_choices"
CONSERVATION_MODE_NODE = "/sys/devices/pci0000:00/0000:00:1f.0/PNP0C09:00/VPC2004:00/conservation_mode"
LEGACY_CONSERVATION_GLOB = "/sys/bus/platform/devices/VPC2004:*/conservation_mode"
BATTERY_DIR = "/sys/class/power_supply/BAT0"
BATTERY_CHARGE_TYPES_NODE = os.path.join(BATTERY_DIR, "charge_types")
POWER_SUPPLY_GLOB = "/sys/class/power_supply/*"
PCI_VENDOR_GLOB = "/sys/bus/pci/devices/*/vendor"
RAPL_ENERGY_NODE = "/sys/class/powercap/intel-rapl:0/energy_uj"
RAPL_MMIO_DIR = "/sys/devices/virtual/powercap/intel-rapl-mmio/intel-rapl-mmio:0"
RAPL_MMIO_PL1_NODE = os.path.join(RAPL_MMIO_DIR, "constraint_0_power_limit_uw")
RAPL_MMIO_PL2_NODE = os.path.join(RAPL_MMIO_DIR, "constraint_1_power_limit_uw")
TCC_OFFSET_NODE = "/sys/devices/pci0000:00/0000:00:04.0/tcc_offset_degree_celsius"
TCC_TJMAX_C = 105
TCC_OFFSET_BOUNDS = (0, 50)
HOTKEY_NODE = "/dev/input/by-path/pci-0000:00:1f.0-platform-VPC2004:00-event"

CONFIG_DIR = os.path.expanduser("~/.config/legion")
CONFIG_JSONC_PATH = os.path.join(CONFIG_DIR, "config.jsonc")
CONFIG_JSON_PATH = os.path.join(CONFIG_DIR, "config.json")
_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
IPC_SOCKET_PATH = os.path.join(_RUNTIME_DIR, f"legion-profile-osd-{os.getuid()}.sock")
CROSS_LOAD_STATE_PATH = os.path.join(_RUNTIME_DIR, f"legion-crossload-{os.getuid()}.json")

# Linux Input Event & VPC2004 Hardware Scancode Constants
KEY_REFRESH_RATE_TOGGLE = 562
KEY_UNKNOWN_VPC = 240
KEY_COPILOT = 193
KEY_FN_N = 618
SCANCODE_FN_L_A = 0x012C
SCANCODE_FN_L_B = 0x012B
SCANCODE_FN_N = 0x012A

# Default MMIO RAPL limits (Watts) per ACPI platform_profile on AC power
DEFAULT_RAPL_MMIO_PROFILES: Dict[str, Dict[str, int]] = {
    "low-power": {"pl1_w": 30, "pl2_w": 30},
    "balanced": {"pl1_w": 45, "pl2_w": 55},
    "performance": {"pl1_w": 65, "pl2_w": 75},
    "max-power": {"pl1_w": 65, "pl2_w": 85},
}
DEFAULT_RAPL_MMIO_BATTERY: Dict[str, int] = {"pl1_w": 30, "pl2_w": 30}
DEFAULT_RAPL_MMIO_LOW_POWER_BATTERY: Dict[str, int] = {"pl1_w": 20, "pl2_w": 20}
RAPL_MMIO_PL1_BOUNDS_W = (15, 165)
RAPL_MMIO_PL2_BOUNDS_W = (15, 210)

# Dynamic CPU+GPU Cross-Load Budget defaults (AC power only)
DEFAULT_CROSS_LOAD_PROFILES: Dict[str, Dict[str, int]] = {
    "performance": {
        "total_budget_w": 200,
        "min_cpu_w": 30,
        "gpu_engage_w": 115,
        "gpu_release_w": 95,
        "step_w": 5,
    },
}

# Hardware Intel TCC activation offset (TjMax = 105 - offset_c)
DEFAULT_TCC_OFFSETS: Dict[str, int] = {
    "low-power": 20,
    "balanced": 20,
    "performance": 20,
    "max-power": 10,
}

# AC Power & GPU TGP Guard defaults
DEFAULT_POWER_GUARD: Dict[str, Any] = {
    "promote_low_power_on_ac": True,
    "min_perf_tgp_w": 140,
}

PLATFORM_PROFILES: Dict[str, Dict[str, Any]] = {
    "low-power": {
        "id": "low-power",
        "alias": "quiet",
        "title": "Quiet Mode",
        "led": "Blue",
        "led_color_code": "\033[1;34m",
        "msg": "🔵 Blue LED • Silent fans, power-saving",
        "icon_file": "quiet.svg",
        "fallback": "battery-charging",
        "fallback_icon": "battery-charging",
        "desc": "Silent fans, low power draw, battery-saving",
    },
    "balanced": {
        "id": "balanced",
        "alias": "balanced",
        "title": "Balanced Mode",
        "led": "White",
        "led_color_code": "\033[1;37m",
        "msg": "⚪ White LED • Dynamic auto power allocation",
        "icon_file": "balanced.svg",
        "fallback": "battery-profile-balanced",
        "fallback_icon": "battery-profile-balanced",
        "desc": "Dynamic auto power allocation",
    },
    "performance": {
        "id": "performance",
        "alias": "perf",
        "title": "Performance Mode",
        "led": "Red",
        "led_color_code": "\033[1;31m",
        "msg": "🔴 Red LED • Full 175W TGP & High CPU boost",
        "icon_file": "performance.svg",
        "fallback": "preferences-system-performance",
        "fallback_icon": "preferences-system-performance",
        "desc": "Full 175W TGP for RTX 5090 & high CPU boost",
    },
    "max-power": {
        "id": "max-power",
        "alias": "extreme",
        "title": "Extreme Mode",
        "led": "Purple",
        "led_color_code": "\033[1;35m",
        "msg": "🟣 Purple LED • Maximum fan curves & peak power",
        "icon_file": "extreme.svg",
        "fallback": "speedometer",
        "fallback_icon": "speedometer",
        "desc": "Max cooling fan curves & peak overclocking",
    },
    "custom": {
        "id": "custom",
        "alias": "custom",
        "title": "Custom Mode",
        "led": "Cyan",
        "led_color_code": "\033[1;36m",
        "msg": "Custom thermal envelope & curves",
        "icon_file": "custom.svg",
        "fallback": "preferences-system",
        "fallback_icon": "preferences-system",
        "desc": "Requires Lenovo Vantage EC tables [Disabled on Linux]",
    },
}

_NVIDIA_RUNTIME_STATUS_NODE: Optional[str] = None


# --- JSONC Config & Numeric Validation ---


def parse_jsonc(text: str) -> Dict[str, Any]:
    """
    Parses a JSONC object (single-line // and multi-line /* */ comments + trailing commas),
    preserving comment-like sequences inside quoted string literals.
    """
    pattern = r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/'

    def _replace(match: re.Match[str]) -> str:
        return match.group(1) or ""

    cleaned = re.sub(pattern, _replace, text, flags=re.DOTALL)
    cleaned = re.sub(r",\s*([\]}])", r"\1", cleaned)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Configuration root must be a JSON object")
    return parsed


def load_config() -> Tuple[Dict[str, Any], Optional[str]]:
    """
    Reads configuration dynamically from ~/.config/legion/config.jsonc (or config.json).
    Returns (config_dict, error_or_None).
    """
    for path in (CONFIG_JSONC_PATH, CONFIG_JSON_PATH):
        if os.path.isfile(path):
            try:
                with open(path) as f:
                    return parse_jsonc(f.read()), None
            except Exception as e:
                return {}, f"{os.path.basename(path)} error: {e}"
    return {}, None


def _clamp_watts(val: Any, bounds: Tuple[int, int], fallback: int) -> int:
    """Safely converts finite numeric config inputs to int and clamps to [low, high]."""
    if isinstance(val, bool):
        num = fallback
    else:
        try:
            fval = float(val)
            num = int(round(fval)) if math.isfinite(fval) else fallback
        except (TypeError, ValueError):
            num = fallback
    return max(bounds[0], min(bounds[1], num))


def _subdict(mapping: Any, key: str) -> Dict[str, Any]:
    """Extracts a nested dict configuration section safely, returning {} for missing or invalid entries."""
    if isinstance(mapping, dict):
        val = mapping.get(key)
        if isinstance(val, dict):
            return val
    return {}


# --- Battery Conservation & Platform Profile ---


def parse_charge_type(raw: str) -> Tuple[Optional[str], List[str]]:
    """
    Parses Linux power_supply charge_types sysfs value (e.g. 'Fast Standard [Long_Life]').
    Returns (active_type, available_choices).
    """
    active: Optional[str] = None
    choices: List[str] = []
    for tok in raw.split():
        if tok.startswith("[") and tok.endswith("]") and len(tok) > 2:
            name = tok[1:-1]
            active = name
            choices.append(name)
        else:
            choices.append(tok)
    return active, choices


def _resolve_conservation_node() -> Tuple[str, str]:
    """
    Returns (node_path, kind) where kind is 'charge_types' (modern Linux power_supply ABI)
    or 'legacy' (deprecated ideapad_acpi conservation_mode, used only when charge_types is absent).
    """
    if os.path.isfile(BATTERY_CHARGE_TYPES_NODE):
        return BATTERY_CHARGE_TYPES_NODE, "charge_types"
    node = CONSERVATION_MODE_NODE
    if not os.path.isfile(node):
        matches = sorted(glob.glob(LEGACY_CONSERVATION_GLOB))
        if matches:
            node = matches[0]
    return node, "legacy"


def get_conservation_mode() -> Tuple[bool, str]:
    """
    Reads battery conservation mode state.
    Uses BAT0/charge_types ('Long_Life' vs 'Standard'/'Fast') exclusively when available.
    """
    node, kind = _resolve_conservation_node()
    if os.path.isfile(node):
        try:
            with open(node) as f:
                raw = f.read().strip()
            if kind == "charge_types":
                active, _ = parse_charge_type(raw)
                return active == "Long_Life", node
            return raw == "1", node
        except OSError:
            pass
    return False, node


def set_conservation_mode(enable: bool) -> Tuple[bool, str]:
    """
    Sets battery conservation mode and verifies sysfs read-back.
    Returns (success, message).
    """
    node, kind = _resolve_conservation_node()
    if not os.path.isfile(node):
        return False, f"Battery charge node not found: {node}"
    if not os.access(node, os.W_OK):
        return False, f"Node not writable: {node}"

    ok_msg = "Conservation 80% ON" if enable else "Full Charge 100% ON"
    try:
        if kind == "charge_types":
            with open(node) as f:
                _, choices = parse_charge_type(f.read().strip())
            target = "Long_Life" if enable else "Standard"
            if target not in choices:
                return False, f"Unsupported charge_type '{target}' (choices: {' '.join(choices)})"
            with open(node, "w") as f:
                f.write(target)
            with open(node) as f:
                actual, _ = parse_charge_type(f.read().strip())
        else:
            target = "1" if enable else "0"
            with open(node, "w") as f:
                f.write(target)
            with open(node) as f:
                actual = f.read().strip()

        if actual != target:
            return False, f"Read-back mismatch: expected {target}, got {actual}"
        return True, ok_msg
    except OSError as exc:
        return False, f"Write failed: {exc.strerror or exc}"


def get_platform_profile() -> Dict[str, Any]:
    """Reads current ACPI platform_profile and returns enriched metadata."""
    raw = "unknown"
    if os.path.isfile(PLATFORM_PROFILE_NODE):
        try:
            with open(PLATFORM_PROFILE_NODE) as f:
                val = f.read().strip()
                if val:
                    raw = val
        except OSError:
            pass

    if raw in PLATFORM_PROFILES:
        return PLATFORM_PROFILES[raw]
    return {
        "id": raw,
        "alias": raw,
        "title": f"{raw.capitalize()} Mode",
        "led": "Unknown",
        "led_color_code": "\033[0m",
        "msg": raw,
        "icon_file": "balanced.svg",
        "fallback_icon": "battery-profile-balanced",
        "desc": raw,
    }


def _read_current_profile_id(profile_id: Optional[str]) -> str:
    if profile_id:
        return profile_id
    if os.path.isfile(PLATFORM_PROFILE_NODE):
        try:
            with open(PLATFORM_PROFILE_NODE) as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


# --- Power Source & NVIDIA PCIe Runtime D3cold Detection ---


def _mains_online_state(psy_dir: str) -> Optional[bool]:
    """Returns None for non-Mains/unreadable supplies, else whether this Mains supply reports online=1."""
    type_p = os.path.join(psy_dir, "type")
    online_p = os.path.join(psy_dir, "online")
    if not (os.path.isfile(type_p) and os.path.isfile(online_p)):
        return None
    try:
        with open(type_p) as ft:
            if ft.read().strip().lower() != "mains":
                return None
    except OSError:
        return None
    try:
        with open(online_p) as fo:
            return fo.read().strip() == "1"
    except OSError:
        return False


def is_ac_online() -> bool:
    """
    Returns True if any Mains AC power supply reports online=1, False if all Mains
    supplies are offline, or True when no Mains power_supply device exists (desktop).
    USB-C PD supplies (type='USB') do not count as full-wattage Mains AC.
    """
    states = [st for st in map(_mains_online_state, sorted(glob.glob(POWER_SUPPLY_GLOB))) if st is not None]
    return not states or any(states)


def is_nvidia_gpu_suspended() -> bool:
    """Checks sysfs to determine if the discrete NVIDIA GPU is in PCIe runtime suspend (D3cold)."""
    global _NVIDIA_RUNTIME_STATUS_NODE
    if _NVIDIA_RUNTIME_STATUS_NODE and os.path.isfile(_NVIDIA_RUNTIME_STATUS_NODE):
        try:
            with open(_NVIDIA_RUNTIME_STATUS_NODE) as sf:
                return sf.read().strip().lower() in ("suspended", "suspending")
        except OSError:
            _NVIDIA_RUNTIME_STATUS_NODE = None

    for v_path in sorted(glob.glob(PCI_VENDOR_GLOB)):
        try:
            with open(v_path) as f:
                if f.read().strip().lower() != "0x10de":
                    continue
            dev_dir = os.path.dirname(v_path)
            cl_path = os.path.join(dev_dir, "class")
            with open(cl_path) as cf:
                if not cf.read().strip().lower().startswith("0x03"):
                    continue
            st_path = os.path.join(dev_dir, "power", "runtime_status")
            if os.path.isfile(st_path):
                _NVIDIA_RUNTIME_STATUS_NODE = st_path
                with open(st_path) as sf:
                    return sf.read().strip().lower() in ("suspended", "suspending")
        except OSError:
            continue
    return False


# --- CPU MMIO RAPL & Intel TCC Thermal Ceiling ---


def get_rapl_mmio_limits() -> Dict[str, Any]:
    """Reads active MMIO RAPL PL1/PL2 power limits (Watts) from intel-rapl-mmio:0."""
    res: Dict[str, Any] = {
        "available": os.path.isdir(RAPL_MMIO_DIR),
        "enabled": None,
        "pl1_w": None,
        "pl2_w": None,
        "writable": False,
    }
    if not res["available"]:
        return res

    try:
        en_p = os.path.join(RAPL_MMIO_DIR, "enabled")
        if os.path.isfile(en_p):
            with open(en_p) as f:
                res["enabled"] = f.read().strip() == "1"
        if os.path.isfile(RAPL_MMIO_PL1_NODE):
            with open(RAPL_MMIO_PL1_NODE) as f:
                res["pl1_w"] = round(int(f.read().strip()) / 1_000_000.0, 1)
        if os.path.isfile(RAPL_MMIO_PL2_NODE):
            with open(RAPL_MMIO_PL2_NODE) as f:
                res["pl2_w"] = round(int(f.read().strip()) / 1_000_000.0, 1)
        res["writable"] = os.access(RAPL_MMIO_PL1_NODE, os.W_OK) and os.access(RAPL_MMIO_PL2_NODE, os.W_OK)
    except (OSError, ValueError):
        pass
    return res


def write_rapl_mmio_watts(pl1_w: int, pl2_w: int) -> Dict[str, Any]:
    """Writes explicit PL1/PL2 Watt limits to intel-rapl-mmio:0 idempotently with readback verification."""
    if not os.path.isfile(RAPL_MMIO_PL1_NODE) or not os.path.isfile(RAPL_MMIO_PL2_NODE):
        return {"applied": False, "changed": False, "reason": "sysfs_missing"}

    pl1_w = _clamp_watts(pl1_w, RAPL_MMIO_PL1_BOUNDS_W, 30)
    pl2_w = max(pl1_w, _clamp_watts(pl2_w, RAPL_MMIO_PL2_BOUNDS_W, pl1_w))

    if not (os.access(RAPL_MMIO_PL1_NODE, os.W_OK) and os.access(RAPL_MMIO_PL2_NODE, os.W_OK)):
        return {"applied": False, "changed": False, "reason": "permission_denied"}

    target_pl1_uw = pl1_w * 1_000_000
    target_pl2_uw = pl2_w * 1_000_000

    try:
        with open(RAPL_MMIO_PL1_NODE) as f1, open(RAPL_MMIO_PL2_NODE) as f2:
            cur_pl1_uw = int(f1.read().strip())
            cur_pl2_uw = int(f2.read().strip())

        if cur_pl1_uw == target_pl1_uw and cur_pl2_uw == target_pl2_uw:
            return {"applied": True, "changed": False, "pl1_w": pl1_w, "pl2_w": pl2_w}

        with open(RAPL_MMIO_PL1_NODE, "w") as f1:
            f1.write(str(target_pl1_uw))
        with open(RAPL_MMIO_PL2_NODE, "w") as f2:
            f2.write(str(target_pl2_uw))

        with open(RAPL_MMIO_PL1_NODE) as f1, open(RAPL_MMIO_PL2_NODE) as f2:
            readback_pl1_uw = int(f1.read().strip())
            readback_pl2_uw = int(f2.read().strip())

        if readback_pl1_uw != target_pl1_uw or readback_pl2_uw != target_pl2_uw:
            return {
                "applied": False,
                "changed": True,
                "reason": "readback_mismatch",
                "pl1_w": pl1_w,
                "pl2_w": pl2_w,
                "readback_pl1_w": readback_pl1_uw // 1_000_000,
                "readback_pl2_w": readback_pl2_uw // 1_000_000,
            }

        return {"applied": True, "changed": True, "pl1_w": pl1_w, "pl2_w": pl2_w}
    except (OSError, ValueError) as e:
        return {"applied": False, "changed": False, "reason": str(e)}


def resolve_rapl_mmio_target(
    profile_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolves the configured base MMIO RAPL PL1/PL2 limits for profile_id and AC/Battery state."""
    if cfg is None:
        cfg, _ = load_config()

    rapl_cfg = _subdict(cfg, "rapl_mmio")
    if rapl_cfg.get("enabled") is False:
        return {"enabled": False, "reason": "disabled"}

    eff_profile = _read_current_profile_id(profile_id)
    default_entry = DEFAULT_RAPL_MMIO_PROFILES.get(eff_profile)
    if not default_entry:
        return {"enabled": False, "reason": "unsupported_profile", "profile": eff_profile}

    prof_override = _subdict(_subdict(rapl_cfg, "profiles"), eff_profile)
    pl1_w = _clamp_watts(prof_override.get("pl1_w"), RAPL_MMIO_PL1_BOUNDS_W, default_entry["pl1_w"])
    pl2_w = _clamp_watts(prof_override.get("pl2_w"), RAPL_MMIO_PL2_BOUNDS_W, default_entry["pl2_w"])

    ac_online = is_ac_online()
    if not ac_online:
        bat_cfg = _subdict(rapl_cfg, "battery")
        if eff_profile == "low-power":
            default_bat = DEFAULT_RAPL_MMIO_LOW_POWER_BATTERY
            bat_src = _subdict(bat_cfg, "low_power")
        else:
            default_bat = DEFAULT_RAPL_MMIO_BATTERY
            bat_src = bat_cfg

        bat_pl1 = _clamp_watts(bat_src.get("pl1_w"), RAPL_MMIO_PL1_BOUNDS_W, default_bat["pl1_w"])
        bat_pl2 = _clamp_watts(bat_src.get("pl2_w"), RAPL_MMIO_PL2_BOUNDS_W, default_bat["pl2_w"])
        pl1_w = min(pl1_w, bat_pl1)
        pl2_w = min(pl2_w, bat_pl2)

    pl2_w = max(pl1_w, pl2_w)
    return {
        "enabled": True,
        "profile": eff_profile,
        "ac_online": ac_online,
        "pl1_w": pl1_w,
        "pl2_w": pl2_w,
    }


def sync_rapl_mmio(profile_id: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Synchronizes intel-rapl-mmio:0 PL1/PL2 constraints to match platform_profile and power source."""
    if not os.path.isfile(RAPL_MMIO_PL1_NODE) or not os.path.isfile(RAPL_MMIO_PL2_NODE):
        return {"applied": False, "changed": False, "reason": "sysfs_missing"}

    target = resolve_rapl_mmio_target(profile_id=profile_id, cfg=cfg)
    if not target["enabled"]:
        return {
            "applied": False,
            "changed": False,
            "reason": target["reason"],
            "profile": target.get("profile"),
        }

    res = write_rapl_mmio_watts(target["pl1_w"], target["pl2_w"])
    res["profile"] = target["profile"]
    res["ac_online"] = target["ac_online"]
    return res


def get_tcc_offset() -> Dict[str, Any]:
    """Reads Intel TCC activation offset (TjMax = 105 - offset_c) from proc_thermal_pci sysfs."""
    res: Dict[str, Any] = {
        "available": os.path.isfile(TCC_OFFSET_NODE),
        "offset_c": None,
        "tjmax_c": None,
        "writable": False,
    }
    if not res["available"]:
        return res
    try:
        with open(TCC_OFFSET_NODE) as f:
            off = int(f.read().strip())
        res["offset_c"] = off
        res["tjmax_c"] = TCC_TJMAX_C - off
        res["writable"] = os.access(TCC_OFFSET_NODE, os.W_OK)
    except (OSError, ValueError):
        pass
    return res


def sync_tcc_offset(profile_id: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Synchronizes Intel TCC activation offset (silicon thermal ceiling) for the active profile."""
    if not os.path.isfile(TCC_OFFSET_NODE):
        return {"applied": False, "changed": False, "reason": "sysfs_missing"}

    if cfg is None:
        cfg, _ = load_config()

    tcc_cfg = _subdict(cfg, "tcc_offset")
    if tcc_cfg.get("enabled") is False:
        return {"applied": False, "changed": False, "reason": "disabled"}

    eff_profile = _read_current_profile_id(profile_id)
    default_off = DEFAULT_TCC_OFFSETS.get(eff_profile)
    if default_off is None:
        return {"applied": False, "changed": False, "reason": "unsupported_profile", "profile": eff_profile}

    profiles_cfg = _subdict(tcc_cfg, "profiles")
    if eff_profile in profiles_cfg and (profiles_cfg[eff_profile] is None or profiles_cfg[eff_profile] is False):
        return {"applied": False, "changed": False, "reason": "profile_disabled", "profile": eff_profile}

    target_off = _clamp_watts(profiles_cfg.get(eff_profile), TCC_OFFSET_BOUNDS, default_off)
    if not os.access(TCC_OFFSET_NODE, os.W_OK):
        return {"applied": False, "changed": False, "reason": "permission_denied", "profile": eff_profile}

    try:
        with open(TCC_OFFSET_NODE) as f:
            cur_off = int(f.read().strip())
        if cur_off == target_off:
            return {
                "applied": True,
                "changed": False,
                "profile": eff_profile,
                "offset_c": target_off,
                "tjmax_c": TCC_TJMAX_C - target_off,
            }
        with open(TCC_OFFSET_NODE, "w") as f:
            f.write(str(target_off))
        with open(TCC_OFFSET_NODE) as f:
            verified_off = int(f.read().strip())
        if verified_off != target_off:
            return {
                "applied": False,
                "changed": False,
                "reason": "bios_locked",
                "profile": eff_profile,
                "offset_c": verified_off,
                "tjmax_c": TCC_TJMAX_C - verified_off,
            }
        return {
            "applied": True,
            "changed": True,
            "profile": eff_profile,
            "offset_c": verified_off,
            "tjmax_c": TCC_TJMAX_C - verified_off,
        }
    except PermissionError:
        return {"applied": False, "changed": False, "reason": "bios_locked", "profile": eff_profile}
    except (OSError, ValueError) as e:
        err_tag = getattr(e, "errno", None)
        reason = f"os_error:{err_tag}" if err_tag is not None else "invalid_value"
        return {"applied": False, "changed": False, "reason": reason, "profile": eff_profile}


# --- Dynamic 200W Cross-Load Governor ---


def get_cross_load_profile_config(
    profile_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Returns effective dynamic CPU+GPU cross-load budget settings for profile_id on AC power,
    or None if cross-load budgeting is disabled or not configured for this profile/power state.
    """
    if not is_ac_online():
        return None

    if cfg is None:
        cfg, _ = load_config()

    cl_cfg = _subdict(cfg, "cross_load")
    if cl_cfg.get("enabled") is False:
        return None

    eff_profile = _read_current_profile_id(profile_id)
    if not eff_profile:
        return None

    profiles_cfg = _subdict(cl_cfg, "profiles")
    dflt_perf = DEFAULT_CROSS_LOAD_PROFILES["performance"]
    if eff_profile in profiles_cfg:
        raw_entry = profiles_cfg[eff_profile]
        if not raw_entry or not isinstance(raw_entry, dict):
            return None
        merged = dict(dflt_perf)
        merged.update(raw_entry)
    else:
        default_entry = DEFAULT_CROSS_LOAD_PROFILES.get(eff_profile)
        if not default_entry:
            return None
        merged = dict(default_entry)

    rapl_target = resolve_rapl_mmio_target(profile_id=eff_profile, cfg=cfg)
    if not rapl_target["enabled"]:
        return None

    base_pl1 = rapl_target["pl1_w"]
    base_pl2 = rapl_target["pl2_w"]
    total_budget_w = _clamp_watts(merged.get("total_budget_w"), (100, 300), dflt_perf["total_budget_w"])
    min_cpu_w = _clamp_watts(merged.get("min_cpu_w"), (15, base_pl1), min(dflt_perf["min_cpu_w"], base_pl1))
    gpu_engage_w = _clamp_watts(merged.get("gpu_engage_w"), (40, 200), dflt_perf["gpu_engage_w"])
    gpu_release_w = _clamp_watts(
        merged.get("gpu_release_w"),
        (25, gpu_engage_w),
        min(dflt_perf["gpu_release_w"], gpu_engage_w),
    )
    step_w = _clamp_watts(merged.get("step_w"), (1, 15), dflt_perf["step_w"])

    return {
        "profile": eff_profile,
        "total_budget_w": total_budget_w,
        "min_cpu_w": min_cpu_w,
        "gpu_engage_w": gpu_engage_w,
        "gpu_release_w": gpu_release_w,
        "step_w": step_w,
        "base_pl1_w": base_pl1,
        "base_pl2_w": base_pl2,
    }


def write_cross_load_state(state: Optional[Dict[str, Any]]) -> None:
    """Atomically writes live cross-load governor status to XDG_RUNTIME_DIR (tmpfs)."""
    try:
        if state is None:
            if os.path.exists(CROSS_LOAD_STATE_PATH):
                os.unlink(CROSS_LOAD_STATE_PATH)
            return
        os.makedirs(os.path.dirname(CROSS_LOAD_STATE_PATH), exist_ok=True)
        tmp_path = f"{CROSS_LOAD_STATE_PATH}.tmp"
        with open(tmp_path, "w") as f:
            json.dump(state, f)
        os.replace(tmp_path, CROSS_LOAD_STATE_PATH)
    except OSError:
        pass


def get_cross_load_state() -> Optional[Dict[str, Any]]:
    """Reads live cross-load governor status written by legion-profile-osd."""
    if not os.path.isfile(CROSS_LOAD_STATE_PATH):
        return None
    try:
        with open(CROSS_LOAD_STATE_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        if not isinstance(pid, bool) and isinstance(pid, int) and pid > 0:
            if not os.path.exists(f"/proc/{pid}"):
                return None
        return data
    except (OSError, ValueError):
        return None


def should_release_nvml_for_d3cold(
    *,
    gpu_w: float,
    dgpu_display_connected: bool,
    idle_elapsed_s: float,
    since_last_probe_s: float,
) -> bool:
    """
    Determines whether --crossload-worker should detach its NVML handle while idle at P8
    so the NVIDIA kernel driver can transition RTX 5090 into PCIe D3cold (0.0W).
    """
    return (
        gpu_w < 20.0
        and not dgpu_display_connected
        and idle_elapsed_s >= 4.0
        and since_last_probe_s >= 60.0
    )


def evaluate_cross_load_step(
    *,
    pstate: int,
    gpu_w: float,
    cur_pl1: int,
    cur_pl2: int,
    active_mode: bool,
    gpu_ema: float,
    idle_streak: int,
    release_streak: int,
    cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Pure state-machine step for the 200W CPU+GPU Cross-Load Governor:
    - Engages active tracking when GPU enters P0..P4 or gpu_w >= gpu_engage_w.
    - Tracks asymmetric EMA (alpha=0.65 rising, 0.25 decaying) to clamp spikes fast.
    - Exits active mode after 3 consecutive ticks at P5+ with gpu_w < gpu_release_w.
    - Clamps CPU PL1/PL2 down immediately (locking PL2=PL1 when headroom < base_pl1),
      and releases upward only after 3 consecutive ticks of lower GPU load.
    """
    base_pl1 = int(cfg["base_pl1_w"])
    base_pl2 = int(cfg["base_pl2_w"])
    total_budget_w = int(cfg["total_budget_w"])
    min_cpu_w = int(cfg["min_cpu_w"])
    gpu_engage_w = int(cfg["gpu_engage_w"])
    gpu_release_w = int(cfg["gpu_release_w"])
    step_w = max(1, int(cfg["step_w"]))

    if not active_mode:
        if pstate <= 4 or gpu_w >= gpu_engage_w:
            gpu_ema = gpu_w
            release_streak = 0
        else:
            return {
                "action": "idle_wait",
                "target_pl1": base_pl1,
                "target_pl2": base_pl2,
                "active_mode": False,
                "gpu_ema": gpu_ema,
                "idle_streak": idle_streak,
                "release_streak": release_streak,
            }
    elif gpu_ema <= 0.0:
        gpu_ema = gpu_w
    else:
        alpha = 0.65 if gpu_w > gpu_ema else 0.25
        gpu_ema = alpha * gpu_w + (1.0 - alpha) * gpu_ema

    if pstate >= 5 and gpu_w < gpu_release_w:
        idle_streak += 1
    else:
        idle_streak = 0

    if idle_streak >= 3:
        return {
            "action": "exit_active",
            "target_pl1": base_pl1,
            "target_pl2": base_pl2,
            "active_mode": False,
            "gpu_ema": gpu_ema,
            "idle_streak": idle_streak,
            "release_streak": 0,
        }

    is_currently_clamped = cur_pl1 < base_pl1 or cur_pl2 < base_pl2
    if not is_currently_clamped and gpu_ema < gpu_engage_w:
        t_pl1, t_pl2 = base_pl1, base_pl2
    else:
        headroom = total_budget_w - gpu_ema
        q = (int(headroom) // step_w) * step_w
        t_pl1 = max(min_cpu_w, min(base_pl1, q))
        t_pl2 = max(t_pl1, min(base_pl2, q))

    if t_pl1 < cur_pl1 or t_pl2 < cur_pl2:
        return {
            "action": "apply",
            "target_pl1": t_pl1,
            "target_pl2": t_pl2,
            "active_mode": True,
            "gpu_ema": gpu_ema,
            "idle_streak": idle_streak,
            "release_streak": 0,
        }

    if t_pl1 > cur_pl1 or t_pl2 > cur_pl2:
        release_streak += 1
        if release_streak >= 3:
            return {
                "action": "apply",
                "target_pl1": t_pl1,
                "target_pl2": t_pl2,
                "active_mode": True,
                "gpu_ema": gpu_ema,
                "idle_streak": idle_streak,
                "release_streak": 0,
            }
        return {
            "action": "hold",
            "target_pl1": cur_pl1,
            "target_pl2": cur_pl2,
            "active_mode": True,
            "gpu_ema": gpu_ema,
            "idle_streak": idle_streak,
            "release_streak": release_streak,
        }

    return {
        "action": "hold",
        "target_pl1": cur_pl1,
        "target_pl2": cur_pl2,
        "active_mode": True,
        "gpu_ema": gpu_ema,
        "idle_streak": idle_streak,
        "release_streak": 0,
    }


# --- NVIDIA GSP Power-Source Sync & Two-Tier GPU TGP Guard ---


def get_power_guard_config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Reads AC power & GPU TGP guard settings from config.jsonc/config.json."""
    if cfg is None:
        cfg, _ = load_config()
    raw = _subdict(cfg, "power_guard")
    promote = raw.get("promote_low_power_on_ac", DEFAULT_POWER_GUARD["promote_low_power_on_ac"])
    min_tgp = _clamp_watts(raw.get("min_perf_tgp_w"), (80, 175), DEFAULT_POWER_GUARD["min_perf_tgp_w"])
    return {
        "promote_low_power_on_ac": bool(promote),
        "min_perf_tgp_w": min_tgp,
    }


def _nv_iowr(nr: int, size: int) -> int:
    return (3 << 30) | (size << 16) | (ord("F") << 8) | nr


NV_PERF_POWER_SOURCE_AC = 0
NV_PERF_POWER_SOURCE_BATTERY = 1
_NV_ESC_RM_FREE = _nv_iowr(0x29, 16)
_NV_ESC_RM_CONTROL = _nv_iowr(0x2A, 32)
_NV_ESC_RM_ALLOC_NVOS21 = _nv_iowr(0x2B, 32)
_NV01_ROOT_CLIENT = 0x00000041
_NV01_DEVICE_0 = 0x00000080
_NV20_SUBDEVICE_0 = 0x00002080
_NV0000_CTRL_CMD_GPU_ATTACH_IDS = 0x00000215
_NV0000_CTRL_GPU_ATTACH_ALL_PROBED_IDS = 0x0000FFFF
_NV2080_CTRL_CMD_PERF_GET_POWERSTATE = 0x2080205A
_NV2080_CTRL_CMD_PERF_SET_POWERSTATE = 0x2080205B
_NV_HANDLE_DEVICE = 0x4C470001
_NV_HANDLE_SUBDEVICE = 0x4C470002
_NV_DEVICE_PARAMS_SIZE = 256
_NV_SUBDEVICE_PARAMS_SIZE = 64


def _nv_power_state_label(val: int) -> str:
    if val == NV_PERF_POWER_SOURCE_AC:
        return "ac"
    if val == NV_PERF_POWER_SOURCE_BATTERY:
        return "battery"
    return f"unknown({val})"


def sync_nvidia_power_source(
    ac_online: Optional[bool] = None,
    allow_wake: bool = False,
    ctl_path: str = "/dev/nvidiactl",
    dev_path: str = "/dev/nvidia0",
) -> Dict[str, Any]:
    """
    Synchronizes NVIDIA GSP/RM external power state (AC=0 vs Battery=1) with Linux
    Mains AC status via non-privileged RM control ioctls (0x2080205a / 0x2080205b).

    Heals the nvidia.ko S3 desync where RmPowerManagement updates GSP directly on S3
    resume without updating rm_power_source_change_event.last_event_val, which drops
    subsequent AC hotplug events and leaves active workloads capped at 60W DC TGP on AC.
    Never wakes a D3cold-suspended dGPU unless allow_wake=True.
    """
    ac_now = is_ac_online() if ac_online is None else bool(ac_online)
    expected = NV_PERF_POWER_SOURCE_AC if ac_now else NV_PERF_POWER_SOURCE_BATTERY
    expected_label = _nv_power_state_label(expected)

    if not allow_wake and is_nvidia_gpu_suspended():
        return {
            "checked": False,
            "ok": True,
            "changed": False,
            "expected": expected_label,
            "reason": "d3cold",
        }

    def _fail(
        reason: str,
        checked: bool = False,
        before: Optional[str] = None,
        after: Optional[str] = None,
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "checked": checked,
            "ok": False,
            "changed": False,
            "expected": expected_label,
            "reason": reason,
        }
        if before is not None:
            out["before"] = before
            out["after"] = after if after is not None else before
        return out

    if not (os.path.exists(ctl_path) and os.path.exists(dev_path)):
        return _fail("device_unavailable")

    if not (os.access(ctl_path, os.R_OK | os.W_OK) and os.access(dev_path, os.R_OK | os.W_OK)):
        return _fail("permission_denied")

    ctl_fd: Optional[int] = None
    dev_fd: Optional[int] = None
    h_client = 0

    def _rm_alloc(fd: int, h_root: int, h_parent: int, h_new: int, h_class: int, addr: int) -> Tuple[int, int]:
        buf = bytearray(struct.pack("<IIIIQII", h_root, h_parent, h_new, h_class, addr, 0, 0))
        fcntl.ioctl(fd, _NV_ESC_RM_ALLOC_NVOS21, buf)
        unpacked = struct.unpack("<IIIIQII", buf)
        return unpacked[2], unpacked[6]

    def _rm_control(fd: int, client: int, h_obj: int, cmd: int, addr: int, size: int) -> int:
        buf = bytearray(struct.pack("<IIIIQII", client, h_obj, cmd, 0, addr, size, 0))
        fcntl.ioctl(fd, _NV_ESC_RM_CONTROL, buf)
        return struct.unpack("<IIIIQII", buf)[6]

    try:
        ctl_fd = os.open(ctl_path, os.O_RDWR | os.O_CLOEXEC)
        dev_fd = os.open(dev_path, os.O_RDWR | os.O_CLOEXEC)

        h_client_out = ctypes.c_uint32(0)
        h_new_root, st_root = _rm_alloc(ctl_fd, 0, 0, 0, _NV01_ROOT_CLIENT, ctypes.addressof(h_client_out))
        if st_root != 0:
            return _fail(f"rm_alloc_client_failed:0x{st_root:x}")
        h_client = int(h_client_out.value or h_new_root)
        if not h_client:
            return _fail("rm_alloc_client_null")

        attach_params = (ctypes.c_uint32 * 33)(*([0xFFFFFFFF] * 33))
        attach_params[0] = _NV0000_CTRL_GPU_ATTACH_ALL_PROBED_IDS
        st_attach = _rm_control(
            ctl_fd,
            h_client,
            h_client,
            _NV0000_CTRL_CMD_GPU_ATTACH_IDS,
            ctypes.addressof(attach_params),
            ctypes.sizeof(attach_params),
        )
        if st_attach != 0:
            return _fail(f"rm_attach_failed:0x{st_attach:x}")

        dev_params = (ctypes.c_ubyte * _NV_DEVICE_PARAMS_SIZE)()
        _, st_dev = _rm_alloc(
            ctl_fd,
            h_client,
            h_client,
            _NV_HANDLE_DEVICE,
            _NV01_DEVICE_0,
            ctypes.addressof(dev_params),
        )
        if st_dev != 0:
            return _fail(f"rm_alloc_device_failed:0x{st_dev:x}")

        sub_params = (ctypes.c_ubyte * _NV_SUBDEVICE_PARAMS_SIZE)()
        _, st_sub = _rm_alloc(
            ctl_fd,
            h_client,
            _NV_HANDLE_DEVICE,
            _NV_HANDLE_SUBDEVICE,
            _NV20_SUBDEVICE_0,
            ctypes.addressof(sub_params),
        )
        if st_sub != 0:
            return _fail(f"rm_alloc_subdevice_failed:0x{st_sub:x}")

        cur_state = ctypes.c_uint32(0xFFFFFFFF)
        st_get = _rm_control(
            ctl_fd,
            h_client,
            _NV_HANDLE_SUBDEVICE,
            _NV2080_CTRL_CMD_PERF_GET_POWERSTATE,
            ctypes.addressof(cur_state),
            4,
        )
        if st_get != 0:
            return _fail(f"rm_get_powerstate_failed:0x{st_get:x}")

        before_val = int(cur_state.value)
        before_label = _nv_power_state_label(before_val)
        if before_val == expected:
            return {
                "checked": True,
                "ok": True,
                "changed": False,
                "before": before_label,
                "after": before_label,
                "expected": expected_label,
            }

        new_state = ctypes.c_uint32(expected)
        st_set = _rm_control(
            ctl_fd,
            h_client,
            _NV_HANDLE_SUBDEVICE,
            _NV2080_CTRL_CMD_PERF_SET_POWERSTATE,
            ctypes.addressof(new_state),
            4,
        )
        if st_set != 0:
            return _fail(f"rm_set_powerstate_failed:0x{st_set:x}", checked=True, before=before_label)

        verify_state = ctypes.c_uint32(0xFFFFFFFF)
        st_ver = _rm_control(
            ctl_fd,
            h_client,
            _NV_HANDLE_SUBDEVICE,
            _NV2080_CTRL_CMD_PERF_GET_POWERSTATE,
            ctypes.addressof(verify_state),
            4,
        )
        if st_ver != 0:
            return _fail(f"rm_verify_powerstate_failed:0x{st_ver:x}", checked=True, before=before_label)

        after_val = int(verify_state.value)
        after_label = _nv_power_state_label(after_val)
        if after_val != expected:
            return _fail("readback_mismatch", checked=True, before=before_label, after=after_label)

        return {
            "checked": True,
            "ok": True,
            "changed": True,
            "before": before_label,
            "after": after_label,
            "expected": expected_label,
        }
    except OSError as e:
        err_code = e.errno if e.errno is not None else str(e)
        return _fail(f"io_error:{err_code}")
    finally:
        if ctl_fd is not None and h_client != 0:
            try:
                free_buf = bytearray(struct.pack("<IIII", h_client, h_client, h_client, 0))
                fcntl.ioctl(ctl_fd, _NV_ESC_RM_FREE, free_buf)
            except OSError:
                pass
        if dev_fd is not None:
            try:
                os.close(dev_fd)
            except OSError:
                pass
        if ctl_fd is not None:
            try:
                os.close(ctl_fd)
            except OSError:
                pass


def get_nvidia_enforced_power_limit_w() -> Optional[float]:
    """
    Queries current GPU enforced.power.limit (W) via nvidia-smi without ever waking a
    D3cold-suspended dGPU or leaking an NVML handle in a long-lived daemon process.
    """
    if is_nvidia_gpu_suspended():
        return None
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    try:
        res = subprocess.run(
            [smi, "--query-gpu=enforced.power.limit", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode != 0 or not res.stdout:
            return None
        raw_out = res.stdout.strip()
        if not raw_out:
            return None
        val = float(raw_out.splitlines()[0])
        return val if math.isfinite(val) else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def trigger_nvidia_powerd_resync() -> bool:
    """
    Non-interactively arms the debounced system nvidia-powerd-resync.timer on AC power.
    Returns True if started (requires polkit/50-nvidia-powerd-resync.rules for non-root).
    """
    if not is_ac_online():
        return False
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    try:
        res = subprocess.run(
            [systemctl, "--no-ask-password", "start", "--no-block", "nvidia-powerd-resync.timer"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def auto_promote_low_power_on_ac(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    On Battery -> AC transition or S3 resume onto AC, promotes 'low-power' to 'balanced'
    so the system does not stay silently capped at Quiet TGP on AC.
    """
    pg = get_power_guard_config(cfg)
    if not pg["promote_low_power_on_ac"] or not is_ac_online():
        return {"promoted": False, "reason": "disabled_or_battery"}

    if not os.path.isfile(PLATFORM_PROFILE_NODE):
        return {"promoted": False, "reason": "sysfs_missing"}
    try:
        with open(PLATFORM_PROFILE_NODE) as f:
            cur = f.read().strip()
    except OSError:
        return {"promoted": False, "reason": "read_error"}

    if cur != "low-power":
        return {"promoted": False, "profile": cur, "reason": "not_low_power"}

    if os.path.isfile(PLATFORM_PROFILE_CHOICES_NODE):
        try:
            with open(PLATFORM_PROFILE_CHOICES_NODE) as f:
                choices = f.read().split()
            if "balanced" not in choices:
                return {"promoted": False, "profile": cur, "reason": "balanced_unsupported"}
        except OSError:
            pass

    if not os.access(PLATFORM_PROFILE_NODE, os.W_OK):
        return {"promoted": False, "profile": cur, "reason": "permission_denied"}

    try:
        with open(PLATFORM_PROFILE_NODE, "w") as f:
            f.write("balanced")
        return {"promoted": True, "from": "low-power", "profile": "balanced"}
    except OSError as e:
        return {"promoted": False, "profile": cur, "reason": f"write_error:{e}"}


def verify_and_recover_gpu_tgp(
    profile_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    force_cycle: bool = False,
    on_internal_cycle: Optional[Callable[[bool], None]] = None,
) -> Dict[str, Any]:
    """
    Verifies GPU enforced.power.limit when in performance/max-power on AC (without waking
    a D3cold GPU).
    - Tier 1: Repairs any NVIDIA GSP Battery/AC power-source desync via sync_nvidia_power_source().
    - Tier 2: If still stuck below min_perf_tgp_w (or force_cycle=True), cycles
      balanced -> target profile on platform_profile (invoking on_internal_cycle(True/False)
      so daemon POLLPRI listeners can suppress transient OSD/governor churn) and arms
      nvidia-powerd-resync.timer.
    """
    if not is_ac_online():
        return {"checked": False, "ok": True, "recovered": False, "reason": "battery"}

    eff_profile = _read_current_profile_id(profile_id)
    is_high_tgp = eff_profile in ("performance", "max-power")
    if not force_cycle and not is_high_tgp:
        return {
            "checked": False,
            "ok": True,
            "recovered": False,
            "reason": "profile_not_high_tgp",
            "profile": eff_profile,
        }

    if is_nvidia_gpu_suspended():
        return {"checked": False, "ok": True, "recovered": False, "reason": "d3cold", "profile": eff_profile}

    pg = get_power_guard_config(cfg)
    min_tgp_w = pg["min_perf_tgp_w"]
    before_w = get_nvidia_enforced_power_limit_w()
    ps_res = sync_nvidia_power_source(ac_online=True)
    ps_changed = bool(ps_res.get("changed"))

    def _outcome(
        *,
        ok: bool,
        recovered: bool,
        after_w: Optional[float],
        cycled: bool = False,
        resync_triggered: bool = False,
    ) -> Dict[str, Any]:
        return {
            "checked": True,
            "ok": ok,
            "recovered": recovered,
            "power_source_synced": ps_changed,
            "power_source_before": ps_res.get("before"),
            "power_source_after": ps_res.get("after"),
            "cycled": cycled,
            "resync_triggered": resync_triggered,
            "before_w": before_w,
            "after_w": after_w,
            "min_tgp_w": min_tgp_w,
            "profile": eff_profile,
        }

    if ps_changed and not force_cycle:
        for _ in range(5):
            time.sleep(0.25)
            if is_nvidia_gpu_suspended():
                return _outcome(ok=True, recovered=True, after_w=None)
            after_ps_w = get_nvidia_enforced_power_limit_w()
            if (after_ps_w is None and before_w is None) or (after_ps_w is not None and after_ps_w >= min_tgp_w):
                return _outcome(ok=True, recovered=True, after_w=after_ps_w)

    if not force_cycle and not ps_changed and (before_w is None or before_w >= min_tgp_w):
        return {
            "checked": before_w is not None,
            "ok": True,
            "recovered": False,
            "power_source_synced": False,
            "enforced_w": before_w,
            "min_tgp_w": min_tgp_w,
            "profile": eff_profile,
        }

    cycled = False
    if is_high_tgp and os.access(PLATFORM_PROFILE_NODE, os.W_OK):
        if on_internal_cycle is not None:
            on_internal_cycle(True)
        try:
            with open(PLATFORM_PROFILE_NODE, "w") as f:
                f.write("balanced")
            time.sleep(0.25)
            with open(PLATFORM_PROFILE_NODE, "w") as f:
                f.write(eff_profile)
            time.sleep(0.4)
            cycled = True
        except OSError:
            cycled = False
        finally:
            if on_internal_cycle is not None:
                on_internal_cycle(False)

    resync_triggered = trigger_nvidia_powerd_resync()
    after_w = get_nvidia_enforced_power_limit_w()
    if is_high_tgp:
        ok_now = (
            is_nvidia_gpu_suspended()
            or (after_w is None and before_w is None)
            or (after_w is not None and after_w >= min_tgp_w)
        )
    else:
        ok_now = bool(ps_res.get("ok"))

    return _outcome(
        ok=ok_now,
        recovered=ps_changed or cycled or resync_triggered,
        after_w=after_w,
        cycled=cycled,
        resync_triggered=resync_triggered,
    )


def send_daemon_ipc(cmd: str) -> bool:
    """Sends a fire-and-forget UNIX datagram command to legion-profile-osd IPC socket."""
    if not os.path.exists(IPC_SOCKET_PATH):
        return False
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.sendto(cmd.encode(), IPC_SOCKET_PATH)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


# --- Event-Driven Daemon Policies (Power Transitions, VPC Scancodes, NumLock Guard) ---


def evaluate_power_event_policy(
    source: str,
    prev_ac_online: Optional[bool],
    ac_now: bool,
) -> Dict[str, bool]:
    """
    Computes exact side-effect policy flags for apply_rapl_mmio(source=...):
    - Drops noisy BAT0 power_supply uevents whenever AC online state did not change.
    - Promotes low-power -> balanced ONLY on S3_RESUME onto AC or Battery -> AC UEVENT.
    - Schedules a follow-up +2.5s post-S3 pass so large FBSR VRAM restores never outlast +1.2s.
    """
    ac_changed = prev_ac_online is not None and prev_ac_online != ac_now
    ac_became_online = prev_ac_online is False and ac_now is True
    skip_redundant_uevent = source == "UEVENT" and prev_ac_online is not None and not ac_changed
    is_explicit_transition = source in ("INIT", "PROFILE", "IPC", "S3_RESUME")
    return {
        "skip_redundant_uevent": skip_redundant_uevent,
        "ac_changed": ac_changed,
        "ac_became_online": ac_became_online,
        "should_auto_promote": ac_now and (source == "S3_RESUME" or (source == "UEVENT" and ac_became_online)),
        "force_restart_crossload": is_explicit_transition,
        "should_sync_gpu_source": is_explicit_transition or ac_changed,
        "should_schedule_tgp_guard": source in ("PROFILE", "IPC", "S3_RESUME") or (source == "UEVENT" and ac_changed),
        "needs_post_s3_followup": source == "S3_RESUME",
    }


def classify_vpc_hotkey_press(code: int, last_scancode: int) -> Optional[str]:
    """
    Classifies an EV_KEY press event (value=1) from ideapad_laptop VPC2004:00:
    - Fn+R: KEY_REFRESH_RATE_TOGGLE (562)
    - Fn+L: Strictly hardware scancodes 0x012c / 0x012b (ignores generic KEY_UNKNOWN_VPC=240
      shared by keyboard backlight brightness 0x0118..0x0126 and RGB presets 0x0120..0x0125)
    - Fn+N: KEY_FN_N (618) or scancode 0x012a
    """
    if code == KEY_REFRESH_RATE_TOGGLE:
        return "fn_r"
    if last_scancode in (SCANCODE_FN_L_A, SCANCODE_FN_L_B):
        return "fn_l"
    if code == KEY_FN_N or last_scancode == SCANCODE_FN_N:
        return "fn_n"
    return None


def numlock_kcminputrc_value(led_on: bool) -> str:
    """Maps hardware LED_NUML state to KDE Plasma kcminputrc [Keyboard] NumLock ('0'=ON, '1'=OFF)."""
    return "0" if led_on else "1"


def should_persist_numlock_state(
    *,
    shutting_down: bool,
    sleeping_or_idle: bool,
    in_s3_sleep: bool,
    in_s3_resume_window: bool,
    last_wake_ts: float,
    now_monotonic: float,
    session_locked: bool,
    graphical_session_active: bool,
) -> bool:
    """
    Guards live EV_LED(LED_NUML) persistence against transient hardware/KWin/Plymouth LED resets
    during shutdown, DPMS sleep, S3 suspend/resume, <4.0s post-wake settle, lockscreen, or VT switch.
    """
    if shutting_down or sleeping_or_idle or in_s3_sleep or in_s3_resume_window:
        return False
    if last_wake_ts > 0.0 and (now_monotonic - last_wake_ts) < 4.0:
        return False
    if session_locked or not graphical_session_active:
        return False
    return True
