import os
import subprocess
from pathlib import Path

import bin.legion_core as lc
import bin.legion_power as lp

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_legion_core_reexports_power_api():
    expected_symbols = [
        "PLATFORM_PROFILE_NODE",
        "LEGACY_CONSERVATION_GLOB",
        "PLATFORM_PROFILES",
        "parse_jsonc",
        "load_config",
        "parse_charge_type",
        "get_conservation_mode",
        "set_conservation_mode",
        "is_ac_online",
        "is_nvidia_gpu_suspended",
        "write_rapl_mmio_watts",
        "resolve_rapl_mmio_target",
        "sync_rapl_mmio",
        "sync_tcc_offset",
        "get_cross_load_profile_config",
        "evaluate_cross_load_step",
        "should_release_nvml_for_d3cold",
        "sync_nvidia_power_source",
        "verify_and_recover_gpu_tgp",
        "auto_promote_low_power_on_ac",
        "evaluate_power_event_policy",
        "classify_vpc_hotkey_press",
        "should_persist_numlock_state",
        "numlock_kcminputrc_value",
    ]
    for sym in expected_symbols:
        assert getattr(lc, sym) is getattr(lp, sym), f"Mismatch on re-exported symbol {sym}"


def test_spd5118_decode_and_telemetry(tmp_path, monkeypatch):
    assert lc._decode_spd5118_temp(0x032C) == 50.8
    assert lc._decode_spd5118_temp(0x0000) == 0.0
    assert lc._decode_spd5118_temp(0x1FF0) == -1.0
    assert lc._decode_spd5118_temp(0xE32C) == 50.8
    assert lc._decode_spd5118_temp(0x07D0) == 125.0
    assert lc._decode_spd5118_temp(0x07D4) is None
    assert lc._decode_spd5118_temp(0x1800) is None

    # hwmon/spd5118 bound -> prefers hwmon without probing i2c-dev
    hwmon_dir = tmp_path / "hwmon99"
    hwmon_dir.mkdir()
    (hwmon_dir / "temp1_input").write_text("47500\n")
    monkeypatch.setattr(lc, "_CACHED_SPD_RESULT", None)
    monkeypatch.setattr(lc, "_CACHED_SPD_I2C_TARGETS", None)
    monkeypatch.setattr(lc, "get_hwmons_by_name", lambda name: [str(hwmon_dir)] if name == "spd5118" else [])
    monkeypatch.setattr(
        lc, "_discover_spd5118_i2c_targets", lambda: (_ for _ in ()).throw(AssertionError("must not touch i2c"))
    )
    res = lc.get_spd_ram_telemetry(ttl=0.0)
    assert res == {"temps_c": [47.5], "source": "hwmon", "error": None}


def test_edid_cta_and_multiblock_parser():
    base = bytearray(128)
    base[0:8] = b"\x00\xFF\xFF\xFF\xFF\xFF\xFF\x00"
    mfg = (7 << 10) | (19 << 5) | 13  # GSM -> LG
    base[8:10] = mfg.to_bytes(2, "big")
    base[10:12] = (0x2323).to_bytes(2, "little")
    base[126] = 2

    ext1 = bytearray(128)
    ext2 = bytearray(128)
    ext2[0] = 0x70
    ext2[20:24] = b"\x00\x00\x00\xFC"
    ext2[25:39] = b"LG ULTRAGEAR\n"

    parsed = lc.parse_edid(bytes(base + ext1 + ext2))
    assert parsed is not None
    assert parsed["vendor"] == "LG"
    assert parsed["model"] == "LG ULTRAGEAR"


def test_lbat_cli_charge_types_and_legacy(tmp_path):
    lbat_src = (REPO_ROOT / "bin" / "lbat").read_text(encoding="utf-8")
    bat_dir = tmp_path / "BAT0"
    bat_dir.mkdir()
    ct_node = bat_dir / "charge_types"
    leg_node = tmp_path / "conservation_mode"
    (bat_dir / "capacity").write_text("80\n")
    (bat_dir / "status").write_text("Not charging\n")

    patched = (
        lbat_src.replace('BAT_DIR="/sys/class/power_supply/BAT0"', f'BAT_DIR="{bat_dir}"')
        .replace(
            'LEGACY_NODE="/sys/devices/pci0000:00/0000:00:1f.0/PNP0C09:00/VPC2004:00/conservation_mode"',
            f'LEGACY_NODE="{leg_node}"',
        )
        .replace("command -v notify-send", "false")
    )
    script = tmp_path / "lbat"
    script.write_text(patched, encoding="utf-8")
    script.chmod(0o755)

    ct_node.write_text("[Fast] Standard Long_Life\n")
    r_fast = subprocess.run([str(script), "status"], capture_output=True, text=True)
    assert r_fast.returncode == 0 and "Rapid Charge Mode" in r_fast.stdout

    ct_node.unlink()
    leg_node.write_text("1\n")
    r_off = subprocess.run([str(script), "off"], capture_output=True, text=True)
    assert r_off.returncode == 0 and leg_node.read_text().strip() == "0"


def test_lmode_cli_custom_guard_and_step_through_balanced(tmp_path):
    lmode_src = (REPO_ROOT / "bin" / "lmode").read_text(encoding="utf-8")
    prof_node = tmp_path / "platform_profile"
    choices_node = tmp_path / "platform_profile_choices"
    log_file = tmp_path / "writes.log"
    prof_node.write_text("low-power\n")
    choices_node.write_text("low-power balanced performance max-power custom\n")

    patched = (
        lmode_src.replace('NODE="/sys/firmware/acpi/platform_profile"', f'NODE="{prof_node}"')
        .replace('CHOICES_NODE="/sys/firmware/acpi/platform_profile_choices"', f'CHOICES_NODE="{choices_node}"')
        .replace('echo "$val" > "$NODE"', f'echo "$val" >> "{log_file}"; echo "$val" > "$NODE"')
        .replace("command -v python3 >/dev/null 2>&1", "false")
    )
    script = tmp_path / "lmode"
    script.write_text(patched, encoding="utf-8")
    script.chmod(0o755)

    r_custom = subprocess.run([str(script), "custom"], capture_output=True, text=True)
    assert r_custom.returncode == 1
    assert "disabled on Linux" in r_custom.stdout

    r_perf = subprocess.run([str(script), "perf"], capture_output=True, text=True)
    assert r_perf.returncode == 0
    assert log_file.read_text().splitlines() == ["balanced", "performance"]


def test_system_sleep_hook_pre_post_and_isolated_sync_gsp(tmp_path):
    hook = REPO_ROOT / "systemd" / "system-sleep" / "nvidia-powerd-resync"

    # 1. 'pre' phase exits 0 without invoking systemctl
    fake_sys = tmp_path / "systemctl"
    sys_log = tmp_path / "systemctl.log"
    fake_sys.write_text(f'#!/bin/sh\necho "$@" >> "{sys_log}"\n', encoding="utf-8")
    fake_sys.chmod(0o755)

    env = {**os.environ, "LEGION_SYSTEMCTL": str(fake_sys)}
    r_pre = subprocess.run(["/bin/sh", str(hook), "pre", "suspend"], env=env, capture_output=True, text=True)
    assert r_pre.returncode == 0 and not sys_log.exists()

    # 2. 'post' phase arms nvidia-powerd-resync.timer non-blocking
    r_post = subprocess.run(["/bin/sh", str(hook), "post", "suspend"], env=env, capture_output=True, text=True)
    assert r_post.returncode == 0
    assert sys_log.read_text().strip() == "start --no-block nvidia-powerd-resync.timer"

    # 3. 'sync-gsp' phase skips cleanly when simulated PCI device is in D3cold (never touches /dev/nvidiactl)
    dgpu = tmp_path / "0000:02:00.0"
    (dgpu / "power").mkdir(parents=True)
    (dgpu / "vendor").write_text("0x10de\n")
    (dgpu / "class").write_text("0x030200\n")
    (dgpu / "power" / "runtime_status").write_text("suspended\n")
    env_gsp = {
        **env,
        "LEGION_PCI_VENDOR_GLOB": str(tmp_path / "*" / "vendor"),
        "LEGION_NV_CTL": str(tmp_path / "missing_ctl"),
        "LEGION_NV_DEV": str(tmp_path / "missing_dev"),
    }
    r_gsp = subprocess.run(["/bin/sh", str(hook), "sync-gsp"], env=env_gsp, capture_output=True, text=True)
    assert r_gsp.returncode == 0
