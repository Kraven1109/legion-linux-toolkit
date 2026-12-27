import errno
import os
import pytest

import bin.legion_power as lp


class TestAcAndD3coldDetection:
    def test_is_ac_online_mains_vs_usbc_partial_dirs_and_errors(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "POWER_SUPPLY_GLOB", str(tmp_path / "*"))

        # Supplies missing either 'online' or 'type' must be skipped cleanly without crashing
        bat = tmp_path / "BAT0"
        bat.mkdir()
        (bat / "type").write_text("Mains\n")  # has type=Mains, NO online file!
        orphan = tmp_path / "ORPHAN"
        orphan.mkdir()
        (orphan / "online").write_text("0\n")  # has online, NO type file!
        assert lp.is_ac_online() is True

        # Mains offline + USB-C PD online -> MUST be False
        adp = tmp_path / "ADP0"
        adp.mkdir()
        (adp / "type").write_text("  Mains \n")
        (adp / "online").write_text(" 0 \n")
        usbc = tmp_path / "ucsi-source-psy-USBC000:001"
        usbc.mkdir()
        (usbc / "type").write_text("USB\n")
        (usbc / "online").write_text("1\n")
        assert lp.is_ac_online() is False

        # OSError reading first Mains supply must not crash scan of second Mains supply
        adp1 = tmp_path / "ADP1"
        adp1.mkdir()
        (adp1 / "type").write_text("MAINS\n")
        (adp1 / "online").write_text(" 1 \n")
        real_open = open

        def fail_adp0(path, *a, **kw):
            if str(adp) in str(path):
                raise OSError(errno.EIO, "io")
            return real_open(path, *a, **kw)

        with monkeypatch.context() as m:
            m.setattr("builtins.open", fail_adp0)
            assert lp.is_ac_online() is True

        # Mains type readable but 'online' unreadable counts as an offline Mains supply (not a desktop)
        adp1_online = adp1 / "online"

        def fail_online_only(path, *a, **kw):
            if str(path) == str(adp1_online):
                raise OSError(errno.EIO, "io")
            return real_open(path, *a, **kw)

        with monkeypatch.context() as m:
            m.setattr("builtins.open", fail_online_only)
            assert lp.is_ac_online() is False

    def test_is_nvidia_gpu_suspended_filters_vendor_class_errors_and_caches(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "PCI_VENDOR_GLOB", str(tmp_path / "*" / "vendor"))
        monkeypatch.setattr(lp, "_NVIDIA_RUNTIME_STATUS_NODE", None)

        # Broken/unreadable first PCI device (0000:00:01.0) must be skipped (`continue`, NOT `break`)
        broken = tmp_path / "0000:00:01.0"
        broken.mkdir()
        (broken / "vendor").write_text("0x10de\n")  # missing 'class' file -> raises OSError!

        # Intel iGPU (0x8086, class 0x030000, suspended) -> ignored
        igpu = tmp_path / "0000:00:02.0"
        (igpu / "power").mkdir(parents=True)
        (igpu / "vendor").write_text("0x8086\n")
        (igpu / "class").write_text("0x030000\n")
        (igpu / "power" / "runtime_status").write_text("suspended\n")

        # NVIDIA HDA Audio function (0x10de, class 0x040300, suspended) -> ignored, continues scan
        nhda = tmp_path / "0000:01:00.1"
        (nhda / "power").mkdir(parents=True)
        (nhda / "vendor").write_text("0x10de\n")
        (nhda / "class").write_text("0x040300\n")
        (nhda / "power" / "runtime_status").write_text("suspended\n")

        # NVIDIA GPU without runtime_status file -> returns False without caching broken path
        no_rt = tmp_path / "0000:01:00.2"
        no_rt.mkdir()
        (no_rt / "vendor").write_text("0x10de\n")
        (no_rt / "class").write_text("0x030000\n")
        assert lp.is_nvidia_gpu_suspended() is False
        assert lp._NVIDIA_RUNTIME_STATUS_NODE is None

        # Uncached scan detecting "suspending" directly on first probe
        dgpu = tmp_path / "0000:02:00.0"
        (dgpu / "power").mkdir(parents=True)
        (dgpu / "vendor").write_text(" 0x10DE \n")
        (dgpu / "class").write_text(" 0x030200 \n")
        st_node = dgpu / "power" / "runtime_status"
        st_node.write_text(" SUSPENDING \n")
        assert lp.is_nvidia_gpu_suspended() is True
        assert lp._NVIDIA_RUNTIME_STATUS_NODE == str(st_node)

        # Uncached scan detecting "suspended" and "active"
        monkeypatch.setattr(lp, "_NVIDIA_RUNTIME_STATUS_NODE", None)
        st_node.write_text(" suspended \n")
        assert lp.is_nvidia_gpu_suspended() is True
        monkeypatch.setattr(lp, "_NVIDIA_RUNTIME_STATUS_NODE", None)
        st_node.write_text(" active \n")
        assert lp.is_nvidia_gpu_suspended() is False

        # Cached reads: suspended / suspending / active
        st_node.write_text(" suspended \n")
        assert lp.is_nvidia_gpu_suspended() is True
        st_node.write_text(" suspending \n")
        assert lp.is_nvidia_gpu_suspended() is True
        st_node.write_text(" active \n")
        assert lp.is_nvidia_gpu_suspended() is False

        # Cached node raising OSError when device disappears resets _NVIDIA_RUNTIME_STATUS_NODE to None
        real_open = open
        (dgpu / "vendor").unlink()

        def fail_st(path, *a, **kw):
            if str(path) == str(st_node):
                raise OSError(errno.ENOENT, "gone")
            return real_open(path, *a, **kw)

        with monkeypatch.context() as m:
            m.setattr("builtins.open", fail_st)
            assert lp.is_nvidia_gpu_suspended() is False
            assert lp._NVIDIA_RUNTIME_STATUS_NODE is None


class TestRaplMmioAndTcc:
    def test_get_and_write_rapl_mmio_watts(self, tmp_path, monkeypatch):
        rdir = tmp_path / "rapl"
        pl1 = rdir / "constraint_0_power_limit_uw"
        pl2 = rdir / "constraint_1_power_limit_uw"
        en = rdir / "enabled"
        monkeypatch.setattr(lp, "RAPL_MMIO_DIR", str(rdir))
        monkeypatch.setattr(lp, "RAPL_MMIO_PL1_NODE", str(pl1))
        monkeypatch.setattr(lp, "RAPL_MMIO_PL2_NODE", str(pl2))

        # Missing dir/files
        assert lp.get_rapl_mmio_limits() == {
            "available": False,
            "enabled": None,
            "pl1_w": None,
            "pl2_w": None,
            "writable": False,
        }
        assert lp.write_rapl_mmio_watts(65, 75) == {
            "applied": False,
            "changed": False,
            "reason": "sysfs_missing",
        }
        assert lp.sync_rapl_mmio("performance") == {
            "applied": False,
            "changed": False,
            "reason": "sysfs_missing",
        }

        # Directory exists without files -> enabled/pl1/pl2 stay None, writable False
        rdir.mkdir()
        assert lp.get_rapl_mmio_limits() == {
            "available": True,
            "enabled": None,
            "pl1_w": None,
            "pl2_w": None,
            "writable": False,
        }

        # Only PL1 exists -> sync_rapl_mmio and write_rapl_mmio_watts still report sysfs_missing
        pl1.write_text("45250000\n")
        assert lp.write_rapl_mmio_watts(45, 55) == {
            "applied": False,
            "changed": False,
            "reason": "sysfs_missing",
        }
        assert lp.sync_rapl_mmio("performance") == {
            "applied": False,
            "changed": False,
            "reason": "sysfs_missing",
        }

        # Fractional microwatts verify exact `/ 1_000_000.0` and `round(..., 1)` (500.05 -> 500.1 vs /1000001 -> 500.0)
        pl1.write_text("500050000\n")
        pl2.write_text("500050000\n")
        en.write_text(" 1 \n")
        assert lp.get_rapl_mmio_limits() == {
            "available": True,
            "enabled": True,
            "pl1_w": 500.1,
            "pl2_w": 500.1,
            "writable": True,
        }
        en.write_text("0\n")
        assert lp.get_rapl_mmio_limits()["enabled"] is False

        # Corrupt sysfs text in get_rapl_mmio_limits is caught gracefully
        pl2.write_text("corrupt\n")
        assert lp.get_rapl_mmio_limits()["pl2_w"] is None
        pl2.write_text("55000000\n")

        # Permission denied if either PL1 or PL2 lacks os.W_OK
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: (mode == os.W_OK) and (p == str(pl1)))
            assert lp.get_rapl_mmio_limits()["writable"] is False
            assert lp.write_rapl_mmio_watts(65, 75) == {
                "applied": False,
                "changed": False,
                "reason": "permission_denied",
            }
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: (mode == os.W_OK) and (p == str(pl2)))
            assert lp.get_rapl_mmio_limits()["writable"] is False
            assert lp.write_rapl_mmio_watts(65, 75) == {
                "applied": False,
                "changed": False,
                "reason": "permission_denied",
            }

        # Invalid pl1_w falls back to 30W; invalid pl2_w falls back to clamped pl1_w
        pl1.write_text("10000000\n")
        pl2.write_text("10000000\n")
        assert lp.write_rapl_mmio_watts("bad", "bad") == {  # type: ignore[arg-type]
            "applied": True,
            "changed": True,
            "pl1_w": 30,
            "pl2_w": 30,
        }
        assert pl1.read_text() == "30000000" and pl2.read_text() == "30000000"

        # Idempotent skip when BOTH match; writes when ONLY PL1 or ONLY PL2 differs
        assert lp.write_rapl_mmio_watts(30, 30) == {
            "applied": True,
            "changed": False,
            "pl1_w": 30,
            "pl2_w": 30,
        }
        assert lp.write_rapl_mmio_watts(30, 45) == {
            "applied": True,
            "changed": True,
            "pl1_w": 30,
            "pl2_w": 45,
        }
        assert lp.write_rapl_mmio_watts(40, 45) == {
            "applied": True,
            "changed": True,
            "pl1_w": 40,
            "pl2_w": 45,
        }

        # Enforces pl2_w >= pl1_w
        assert lp.write_rapl_mmio_watts(65, 40) == {
            "applied": True,
            "changed": True,
            "pl1_w": 65,
            "pl2_w": 65,
        }

        # Readback mismatch on PL1 or PL2 with integer floor division (`// 1_000_000`)
        real_open = open

        def make_clamping_sysfs(clamp_pl1=None, clamp_pl2=None):
            class ClampingSysfs:
                def __init__(self, path, mode="r", *a, **kw):
                    self.path = path
                    self.mode = mode
                    self.buf = ""

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    if "w" in self.mode:
                        val = self.buf
                        if self.path == str(pl1) and clamp_pl1 is not None:
                            val = clamp_pl1
                        elif self.path == str(pl2) and clamp_pl2 is not None:
                            val = clamp_pl2
                        with real_open(self.path, "w") as wf:
                            wf.write(val)

                def read(self):
                    with real_open(self.path) as rf:
                        return rf.read()

                def write(self, s):
                    self.buf += s

            return ClampingSysfs

        with monkeypatch.context() as m:
            m.setattr("builtins.open", make_clamping_sysfs(clamp_pl1="60000000"))
            mm1 = lp.write_rapl_mmio_watts(65, 75)
            assert mm1 == {
                "applied": False,
                "changed": True,
                "reason": "readback_mismatch",
                "pl1_w": 65,
                "pl2_w": 75,
                "readback_pl1_w": 60,
                "readback_pl2_w": 75,
            }
            assert isinstance(mm1["readback_pl1_w"], int) and isinstance(mm1["readback_pl2_w"], int)

        with monkeypatch.context() as m:
            m.setattr("builtins.open", make_clamping_sysfs(clamp_pl2="60000000"))
            mm2 = lp.write_rapl_mmio_watts(65, 75)
            assert mm2["reason"] == "readback_mismatch" and mm2["readback_pl2_w"] == 60

        # OSError / ValueError during write returns applied=False, changed=False, reason=str(e)
        pl1.write_text("not_an_int\n")
        err_res = lp.write_rapl_mmio_watts(65, 75)
        assert err_res["applied"] is False and err_res["changed"] is False and "not_an_int" in err_res["reason"]

    def test_resolve_and_sync_rapl_mmio_ac_battery_and_config_overrides(self, tmp_path, monkeypatch):
        rdir = tmp_path / "rapl"
        rdir.mkdir()
        pl1 = rdir / "constraint_0_power_limit_uw"
        pl2 = rdir / "constraint_1_power_limit_uw"
        pl1.write_text("30000000\n")
        pl2.write_text("30000000\n")
        prof_node = tmp_path / "platform_profile"
        prof_node.write_text("performance\n")

        monkeypatch.setattr(lp, "RAPL_MMIO_DIR", str(rdir))
        monkeypatch.setattr(lp, "RAPL_MMIO_PL1_NODE", str(pl1))
        monkeypatch.setattr(lp, "RAPL_MMIO_PL2_NODE", str(pl2))
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_NODE", str(prof_node))
        monkeypatch.setattr(lp, "is_ac_online", lambda: True)

        # cfg=None delegates to load_config()
        monkeypatch.setattr(
            lp,
            "load_config",
            lambda: ({"rapl_mmio": {"profiles": {"performance": {"pl1_w": 70, "pl2_w": 90}}}}, None),
        )
        assert lp.resolve_rapl_mmio_target("performance", cfg=None) == {
            "enabled": True,
            "profile": "performance",
            "ac_online": True,
            "pl1_w": 70,
            "pl2_w": 90,
        }
        assert lp.sync_rapl_mmio("performance", cfg=None) == {
            "applied": True,
            "changed": True,
            "pl1_w": 70,
            "pl2_w": 90,
            "profile": "performance",
            "ac_online": True,
        }

        # Explicit profile_id overrides PLATFORM_PROFILE_NODE
        assert lp.sync_rapl_mmio("balanced", cfg={}) == {
            "applied": True,
            "changed": True,
            "pl1_w": 45,
            "pl2_w": 55,
            "profile": "balanced",
            "ac_online": True,
        }

        # Disabled & unsupported profile propagate exact reason & profile
        assert lp.resolve_rapl_mmio_target("performance", cfg={"rapl_mmio": {"enabled": False}}) == {
            "enabled": False,
            "reason": "disabled",
        }
        assert lp.sync_rapl_mmio("performance", cfg={"rapl_mmio": {"enabled": False}}) == {
            "applied": False,
            "changed": False,
            "reason": "disabled",
            "profile": None,
        }
        assert lp.sync_rapl_mmio("custom", cfg={}) == {
            "applied": False,
            "changed": False,
            "reason": "unsupported_profile",
            "profile": "custom",
        }

        # Malformed non-dict sections and invalid override values fall back to profile defaults
        bad_cfg = {
            "rapl_mmio": {
                "profiles": {"balanced": {"pl1_w": "bad", "pl2_w": "bad"}},
                "battery": {"pl1_w": "bad", "pl2_w": "bad", "low_power": {"pl1_w": "bad", "pl2_w": "bad"}},
            }
        }
        assert lp.resolve_rapl_mmio_target("balanced", cfg=bad_cfg) == {
            "enabled": True,
            "profile": "balanced",
            "ac_online": True,
            "pl1_w": 45,
            "pl2_w": 55,
        }

        # Battery mode with invalid values falls back to 30/30 and 20/20, and honors valid custom battery overrides
        monkeypatch.setattr(lp, "is_ac_online", lambda: False)
        assert lp.resolve_rapl_mmio_target("balanced", cfg=bad_cfg)["pl1_w"] == 30
        assert lp.resolve_rapl_mmio_target("balanced", cfg=bad_cfg)["pl2_w"] == 30
        assert lp.resolve_rapl_mmio_target("low-power", cfg=bad_cfg)["pl1_w"] == 20
        assert lp.resolve_rapl_mmio_target("low-power", cfg=bad_cfg)["pl2_w"] == 20

        custom_bat_cfg = {
            "rapl_mmio": {
                "battery": {
                    "pl1_w": 28,
                    "pl2_w": 35,
                    "low_power": {"pl1_w": 18, "pl2_w": 24},
                }
            }
        }
        assert lp.resolve_rapl_mmio_target("performance", cfg=custom_bat_cfg) == {
            "enabled": True,
            "profile": "performance",
            "ac_online": False,
            "pl1_w": 28,
            "pl2_w": 35,
        }
        assert lp.resolve_rapl_mmio_target("low-power", cfg=custom_bat_cfg) == {
            "enabled": True,
            "profile": "low-power",
            "ac_online": False,
            "pl1_w": 18,
            "pl2_w": 24,
        }
        # AC profile lower than battery cap keeps the lower AC limit via min(pl_w, bat_pl)
        assert lp.resolve_rapl_mmio_target(
            "balanced",
            cfg={"rapl_mmio": {"profiles": {"balanced": {"pl1_w": 22, "pl2_w": 20}}}},
        ) == {
            "enabled": True,
            "profile": "balanced",
            "ac_online": False,
            "pl1_w": 22,
            "pl2_w": 22,
        }

    def test_get_and_sync_tcc_offset(self, tmp_path, monkeypatch):
        tcc_node = tmp_path / "tcc_offset"
        prof_node = tmp_path / "platform_profile"
        prof_node.write_text("max-power\n")
        monkeypatch.setattr(lp, "TCC_OFFSET_NODE", str(tcc_node))
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_NODE", str(prof_node))

        assert lp.get_tcc_offset() == {"available": False, "offset_c": None, "tjmax_c": None, "writable": False}
        assert lp.sync_tcc_offset("performance", cfg={}) == {
            "applied": False,
            "changed": False,
            "reason": "sysfs_missing",
        }

        tcc_node.write_text(" 20 \n")
        assert lp.get_tcc_offset() == {"available": True, "offset_c": 20, "tjmax_c": 85, "writable": True}
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: (mode == os.W_OK) and False)
            assert lp.get_tcc_offset()["writable"] is False

        # Corrupt value in get_tcc_offset & sync_tcc_offset
        tcc_node.write_text("not_int\n")
        assert lp.get_tcc_offset() == {"available": True, "offset_c": None, "tjmax_c": None, "writable": False}
        assert lp.sync_tcc_offset("performance", cfg={}) == {
            "applied": False,
            "changed": False,
            "reason": "invalid_value",
            "profile": "performance",
        }

        # Idempotent at non-zero offset 20 verifies `105 - 20 == 85` (not `105 + 20`)
        tcc_node.write_text("20\n")
        assert lp.sync_tcc_offset("performance", cfg={}) == {
            "applied": True,
            "changed": False,
            "profile": "performance",
            "offset_c": 20,
            "tjmax_c": 85,
        }

        # cfg=None delegates to load_config()
        monkeypatch.setattr(lp, "load_config", lambda: ({"tcc_offset": {"profiles": {"performance": 12}}}, None))
        assert lp.sync_tcc_offset("performance", cfg=None) == {
            "applied": True,
            "changed": True,
            "profile": "performance",
            "offset_c": 12,
            "tjmax_c": 93,
        }

        # Invalid profile override string falls back to default_off (20)
        assert lp.sync_tcc_offset("performance", cfg={"tcc_offset": {"profiles": {"performance": "bad"}}}) == {
            "applied": True,
            "changed": True,
            "profile": "performance",
            "offset_c": 20,
            "tjmax_c": 85,
        }

        # Disabled / unsupported / profile_disabled (both False and None)
        assert lp.sync_tcc_offset("performance", cfg={"tcc_offset": {"enabled": False}}) == {
            "applied": False,
            "changed": False,
            "reason": "disabled",
        }
        assert lp.sync_tcc_offset("custom", cfg={}) == {
            "applied": False,
            "changed": False,
            "reason": "unsupported_profile",
            "profile": "custom",
        }
        for dis_val in (False, None):
            assert lp.sync_tcc_offset("performance", cfg={"tcc_offset": {"profiles": {"performance": dis_val}}}) == {
                "applied": False,
                "changed": False,
                "reason": "profile_disabled",
                "profile": "performance",
            }

        # Offset 0 (105C) is valid
        assert lp.sync_tcc_offset("performance", cfg={"tcc_offset": {"profiles": {"performance": 0}}}) == {
            "applied": True,
            "changed": True,
            "profile": "performance",
            "offset_c": 0,
            "tjmax_c": 105,
        }
        # Reads profile_id from PLATFORM_PROFILE_NODE ("max-power" -> offset 10 -> 95C)
        assert lp.sync_tcc_offset(None, cfg={}) == {
            "applied": True,
            "changed": True,
            "profile": "max-power",
            "offset_c": 10,
            "tjmax_c": 95,
        }

        # Permission denied via os.access(W_OK)
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: (mode == os.W_OK) and False)
            assert lp.sync_tcc_offset("performance", cfg={}) == {
                "applied": False,
                "changed": False,
                "reason": "permission_denied",
                "profile": "performance",
            }

        # BIOS locked (write ignored by hardware)
        class LockedTcc:
            def __init__(self, *_a, **_kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                pass

            def read(self):
                return "15\n"

            def write(self, _s):
                pass

        with monkeypatch.context() as m:
            m.setattr("builtins.open", LockedTcc)
            assert lp.sync_tcc_offset("performance", cfg={}) == {
                "applied": False,
                "changed": False,
                "reason": "bios_locked",
                "profile": "performance",
                "offset_c": 15,
                "tjmax_c": 90,
            }

        # PermissionError -> bios_locked; OSError with errno -> os_error:<errno>
        with monkeypatch.context() as m:
            m.setattr("builtins.open", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")))
            assert lp.sync_tcc_offset("performance", cfg={}) == {
                "applied": False,
                "changed": False,
                "reason": "bios_locked",
                "profile": "performance",
            }
        with monkeypatch.context() as m:
            m.setattr("builtins.open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EIO, "io")))
            assert lp.sync_tcc_offset("performance", cfg={}) == {
                "applied": False,
                "changed": False,
                "reason": f"os_error:{errno.EIO}",
                "profile": "performance",
            }


class TestCrossLoadGovernor:
    def test_cross_load_config_bounds_and_state_file(self, tmp_path, monkeypatch):
        prof_node = tmp_path / "platform_profile"
        prof_node.write_text("performance\n")
        state_file = tmp_path / "run" / "crossload.json"
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_NODE", str(prof_node))
        monkeypatch.setattr(lp, "CROSS_LOAD_STATE_PATH", str(state_file))

        # Disabled on Battery
        monkeypatch.setattr(lp, "is_ac_online", lambda: False)
        assert lp.get_cross_load_profile_config("performance", cfg={}) is None

        monkeypatch.setattr(lp, "is_ac_online", lambda: True)
        # Empty profile ID when sysfs file missing -> None
        prof_node.unlink()
        assert lp.get_cross_load_profile_config(None, cfg={}) is None
        prof_node.write_text("performance\n")

        # cfg=None delegates to load_config()
        monkeypatch.setattr(
            lp,
            "load_config",
            lambda: ({"cross_load": {"profiles": {"performance": {"total_budget_w": 190}}}}, None),
        )
        c_loaded = lp.get_cross_load_profile_config(None, cfg=None)
        assert c_loaded is not None and c_loaded["total_budget_w"] == 190

        # Default performance config
        assert lp.get_cross_load_profile_config("performance", cfg={}) == {
            "profile": "performance",
            "total_budget_w": 200,
            "min_cpu_w": 30,
            "gpu_engage_w": 115,
            "gpu_release_w": 95,
            "step_w": 5,
            "base_pl1_w": 65,
            "base_pl2_w": 75,
        }
        assert lp.get_cross_load_profile_config("max-power", cfg={}) is None
        assert lp.get_cross_load_profile_config("performance", cfg={"cross_load": {"enabled": False}}) is None
        for bad_entry in (False, {}, "not_dict"):
            assert (
                lp.get_cross_load_profile_config(
                    "performance", cfg={"cross_load": {"profiles": {"performance": bad_entry}}}
                )
                is None
            )
        assert lp.get_cross_load_profile_config("performance", cfg={"rapl_mmio": {"enabled": False}}) is None

        # Partial custom profile inherits all 5 defaults from performance template
        bal_default = lp.get_cross_load_profile_config(
            "balanced",
            cfg={"cross_load": {"profiles": {"balanced": {"step_w": 5}}}},
        )
        assert bal_default == {
            "profile": "balanced",
            "total_budget_w": 200,
            "min_cpu_w": 30,
            "gpu_engage_w": 115,
            "gpu_release_w": 95,
            "step_w": 5,
            "base_pl1_w": 45,
            "base_pl2_w": 55,
        }

        # Invalid field values fall back to exact defaults (including when base_pl1 < 30 -> min(30, base_pl1))
        low_bad = lp.get_cross_load_profile_config(
            "balanced",
            cfg={
                "rapl_mmio": {"profiles": {"balanced": {"pl1_w": 22, "pl2_w": 25}}},
                "cross_load": {
                    "profiles": {
                        "balanced": {
                            "total_budget_w": "bad",
                            "min_cpu_w": "bad",
                            "gpu_engage_w": "bad",
                            "gpu_release_w": "bad",
                            "step_w": "bad",
                        }
                    }
                },
            },
        )
        assert low_bad == {
            "profile": "balanced",
            "total_budget_w": 200,
            "min_cpu_w": 22,
            "gpu_engage_w": 115,
            "gpu_release_w": 95,
            "step_w": 5,
            "base_pl1_w": 22,
            "base_pl2_w": 25,
        }

        # Exact lower and upper clamp bounds on all 5 parameters
        low_clamped = lp.get_cross_load_profile_config(
            "performance",
            cfg={
                "cross_load": {
                    "profiles": {
                        "performance": {
                            "total_budget_w": 99,
                            "min_cpu_w": 14,
                            "gpu_engage_w": 39,
                            "gpu_release_w": 24,
                            "step_w": 0,
                        }
                    }
                }
            },
        )
        assert low_clamped == {
            "profile": "performance",
            "total_budget_w": 100,
            "min_cpu_w": 15,
            "gpu_engage_w": 40,
            "gpu_release_w": 25,
            "step_w": 1,
            "base_pl1_w": 65,
            "base_pl2_w": 75,
        }

        high_clamped = lp.get_cross_load_profile_config(
            "performance",
            cfg={
                "cross_load": {
                    "profiles": {
                        "performance": {
                            "total_budget_w": 301,
                            "min_cpu_w": 90,
                            "gpu_engage_w": 201,
                            "gpu_release_w": 250,
                            "step_w": 16,
                        }
                    }
                }
            },
        )
        assert high_clamped == {
            "profile": "performance",
            "total_budget_w": 300,
            "min_cpu_w": 65,
            "gpu_engage_w": 200,
            "gpu_release_w": 200,
            "step_w": 15,
            "base_pl1_w": 65,
            "base_pl2_w": 75,
        }

        # State file lifecycle & PID edge cases (bool, string, 0, 1, dead PID, non-dict JSON, corrupt JSON)
        assert lp.get_cross_load_state() is None
        lp.write_cross_load_state(None)  # noop when absent

        payload = {"pid": os.getpid(), "status": "clamping", "gpu_w": 172.5}
        lp.write_cross_load_state(payload)
        assert lp.get_cross_load_state() == payload

        # pid=0, pid=True, pid="abc" are not treated as positive process IDs to lookup in /proc
        for non_pos_pid in (0, -1, True, "not_int", None):
            lp.write_cross_load_state({"pid": non_pos_pid, "status": "idle"})
            assert lp.get_cross_load_state() == {"pid": non_pos_pid, "status": "idle"}

        # pid=1 checked via os.path.exists("/proc/1") specifically
        checked_paths = []
        with monkeypatch.context() as m:
            m.setattr(lp.os.path, "exists", lambda p: checked_paths.append(p) or False)
            lp.write_cross_load_state({"pid": 1, "status": "clamping"})
            assert lp.get_cross_load_state() is None
            assert "/proc/1" in checked_paths

        # Non-dict JSON and invalid JSON return None
        state_file.write_text("[1, 2, 3]")
        assert lp.get_cross_load_state() is None
        state_file.write_text("{corrupt")
        assert lp.get_cross_load_state() is None

        # write_cross_load_state(None) removes file; OSError is swallowed safely
        state_file.write_text("{}")
        lp.write_cross_load_state(None)
        assert not state_file.exists()
        with monkeypatch.context() as m:
            m.setattr(lp.os, "makedirs", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ro fs")))
            lp.write_cross_load_state({"status": "idle"})

    def test_should_release_nvml_for_d3cold_exact_boundaries(self):
        assert (
            lp.should_release_nvml_for_d3cold(
                gpu_w=19.9, dgpu_display_connected=False, idle_elapsed_s=4.0, since_last_probe_s=60.0
            )
            is True
        )
        assert (
            lp.should_release_nvml_for_d3cold(
                gpu_w=20.0, dgpu_display_connected=False, idle_elapsed_s=4.0, since_last_probe_s=60.0
            )
            is False
        )
        assert (
            lp.should_release_nvml_for_d3cold(
                gpu_w=5.0, dgpu_display_connected=True, idle_elapsed_s=10.0, since_last_probe_s=120.0
            )
            is False
        )
        assert (
            lp.should_release_nvml_for_d3cold(
                gpu_w=5.0, dgpu_display_connected=False, idle_elapsed_s=3.99, since_last_probe_s=120.0
            )
            is False
        )
        assert (
            lp.should_release_nvml_for_d3cold(
                gpu_w=5.0, dgpu_display_connected=False, idle_elapsed_s=4.0, since_last_probe_s=59.99
            )
            is False
        )

    def test_evaluate_cross_load_step_full_lifecycle_and_boundaries(self):
        cfg = {
            "base_pl1_w": 65,
            "base_pl2_w": 75,
            "total_budget_w": 200,
            "min_cpu_w": 30,
            "gpu_engage_w": 115,
            "gpu_release_w": 95,
            "step_w": 5,
        }

        # 1. Idle P5+ below engage threshold -> exact idle_wait dict
        assert lp.evaluate_cross_load_step(
            pstate=5,
            gpu_w=114.9,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=False,
            gpu_ema=12.5,
            idle_streak=1,
            release_streak=2,
            cfg=cfg,
        ) == {
            "action": "idle_wait",
            "target_pl1": 65,
            "target_pl2": 75,
            "active_mode": False,
            "gpu_ema": 12.5,
            "idle_streak": 1,
            "release_streak": 2,
        }

        # Engage via pstate == 4 alone when previously clamped resets release_streak=0 before tick-1 increment (-> 1)
        eng_p4_clamped = lp.evaluate_cross_load_step(
            pstate=4,
            gpu_w=50.0,
            cur_pl1=30,
            cur_pl2=30,
            active_mode=False,
            gpu_ema=99.0,
            idle_streak=2,
            release_streak=2,
            cfg=cfg,
        )
        assert eng_p4_clamped == {
            "action": "hold",
            "target_pl1": 30,
            "target_pl2": 30,
            "active_mode": True,
            "gpu_ema": 50.0,
            "idle_streak": 0,
            "release_streak": 1,
        }

        # Hysteresis band (budget=180, engage=115, gpu_ema=110 -> headroom=70 < base_pl2=75):
        # - Unclamped (65, 75) stays unclamped (65, 75) because gpu_ema < gpu_engage_w
        # - Clamped on PL2 only (65, 65) or PL1 only (60, 75) stays in budget tracking (-> 65, 70)
        hyst_cfg = {**cfg, "total_budget_w": 180}
        assert lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=110.0,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=True,
            gpu_ema=110.0,
            idle_streak=0,
            release_streak=0,
            cfg=hyst_cfg,
        ) == {
            "action": "hold",
            "target_pl1": 65,
            "target_pl2": 75,
            "active_mode": True,
            "gpu_ema": 110.0,
            "idle_streak": 0,
            "release_streak": 0,
        }
        assert lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=110.0,
            cur_pl1=65,
            cur_pl2=65,
            active_mode=True,
            gpu_ema=110.0,
            idle_streak=0,
            release_streak=2,
            cfg=hyst_cfg,
        ) == {
            "action": "apply",
            "target_pl1": 65,
            "target_pl2": 70,
            "active_mode": True,
            "gpu_ema": 110.0,
            "idle_streak": 0,
            "release_streak": 0,
        }
        assert lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=110.0,
            cur_pl1=60,
            cur_pl2=75,
            active_mode=True,
            gpu_ema=110.0,
            idle_streak=0,
            release_streak=0,
            cfg=hyst_cfg,
        ) == {
            "action": "apply",
            "target_pl1": 65,
            "target_pl2": 70,
            "active_mode": True,
            "gpu_ema": 110.0,
            "idle_streak": 0,
            "release_streak": 0,
        }

        # Engage via gpu_w == gpu_engage_w (115.0) alone even at pstate == 5, and clamp when budget=180!
        tight_cfg = {**cfg, "total_budget_w": 180, "step_w": 1}
        eng_w = lp.evaluate_cross_load_step(
            pstate=5,
            gpu_w=115.0,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=False,
            gpu_ema=0.0,
            idle_streak=0,
            release_streak=0,
            cfg=tight_cfg,
        )
        # headroom = 180 - 115 = 65 == base_pl1 -> t_pl1=65, t_pl2=65 (< cur_pl2 75 -> apply immediately!)
        assert eng_w == {
            "action": "apply",
            "target_pl1": 65,
            "target_pl2": 65,
            "active_mode": True,
            "gpu_ema": 115.0,
            "idle_streak": 0,
            "release_streak": 0,
        }

        # step_w=0 in raw dict is guarded to 1 without ZeroDivisionError, and gpu_ema<=0 seeds directly
        seed_zero = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=100.0,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=True,
            gpu_ema=0.0,
            idle_streak=0,
            release_streak=0,
            cfg={**cfg, "step_w": 0},
        )
        assert seed_zero["gpu_ema"] == 100.0

        # Small positive gpu_ema=0.5 MUST use EMA (0.65*100 + 0.35*0.5 = 65.175), NOT re-seed to 100.0!
        seed_pos = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=100.0,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=True,
            gpu_ema=0.5,
            idle_streak=0,
            release_streak=0,
            cfg=cfg,
        )
        assert seed_pos["gpu_ema"] == pytest.approx(65.175)

        # Equal gpu_w/gpu_ema takes the decay branch (alpha=0.25), which is exact; alpha=0.65 drifts by 1 ulp
        eq = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=124.55,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=True,
            gpu_ema=124.55,
            idle_streak=0,
            release_streak=0,
            cfg=cfg,
        )
        assert eq["gpu_ema"] == 124.55

        # 2. Sudden 175W spike at P4 engages AND clamps immediately to 30/30W on tick 1
        s1 = lp.evaluate_cross_load_step(
            pstate=4,
            gpu_w=175.0,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=False,
            gpu_ema=0.0,
            idle_streak=2,
            release_streak=2,
            cfg=cfg,
        )
        assert s1 == {
            "action": "apply",
            "target_pl1": 30,
            "target_pl2": 30,
            "active_mode": True,
            "gpu_ema": 175.0,
            "idle_streak": 0,
            "release_streak": 0,
        }

        # 3. Asymmetric EMA decay & 3-tick release hold -> apply
        cur_ema = s1["gpu_ema"]
        rel = 0
        for tick in (1, 2):
            st = lp.evaluate_cross_load_step(
                pstate=4,
                gpu_w=115.0,
                cur_pl1=30,
                cur_pl2=30,
                active_mode=True,
                gpu_ema=cur_ema,
                idle_streak=0,
                release_streak=rel,
                cfg=cfg,
            )
            assert st == {
                "action": "hold",
                "target_pl1": 30,
                "target_pl2": 30,
                "active_mode": True,
                "gpu_ema": st["gpu_ema"],
                "idle_streak": 0,
                "release_streak": tick,
            }
            cur_ema = st["gpu_ema"]
            rel = st["release_streak"]

        assert cur_ema == pytest.approx(148.75)
        st3 = lp.evaluate_cross_load_step(
            pstate=4,
            gpu_w=115.0,
            cur_pl1=30,
            cur_pl2=30,
            active_mode=True,
            gpu_ema=cur_ema,
            idle_streak=0,
            release_streak=rel,
            cfg=cfg,
        )
        assert st3 == {
            "action": "apply",
            "target_pl1": 55,
            "target_pl2": 55,
            "active_mode": True,
            "gpu_ema": pytest.approx(140.3125),
            "idle_streak": 0,
            "release_streak": 0,
        }

        # 4. Partial PL2-only clamp (cur_pl1=65, cur_pl2=70):
        # - downward clamp when ONLY PL2 drops (65, 70 -> 65, 65)
        pl2_down = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=135.0,
            cur_pl1=65,
            cur_pl2=70,
            active_mode=True,
            gpu_ema=135.0,
            idle_streak=0,
            release_streak=2,
            cfg=cfg,
        )
        assert pl2_down == {
            "action": "apply",
            "target_pl1": 65,
            "target_pl2": 65,
            "active_mode": True,
            "gpu_ema": 135.0,
            "idle_streak": 0,
            "release_streak": 0,
        }

        # - upward release when ONLY PL2 rises (65, 70 -> 65, 75 when gpu_ema=110 < 115)
        pl2_rel_hold = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=110.0,
            cur_pl1=65,
            cur_pl2=70,
            active_mode=True,
            gpu_ema=110.0,
            idle_streak=0,
            release_streak=1,
            cfg=cfg,
        )
        assert pl2_rel_hold["action"] == "hold" and pl2_rel_hold["release_streak"] == 2
        pl2_rel_apply = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=110.0,
            cur_pl1=65,
            cur_pl2=70,
            active_mode=True,
            gpu_ema=110.0,
            idle_streak=0,
            release_streak=2,
            cfg=cfg,
        )
        assert pl2_rel_apply == {
            "action": "apply",
            "target_pl1": 65,
            "target_pl2": 75,
            "active_mode": True,
            "gpu_ema": 110.0,
            "idle_streak": 0,
            "release_streak": 0,
        }

        # Steady-state hold when target equals cur resets release_streak to 0
        steady = lp.evaluate_cross_load_step(
            pstate=2,
            gpu_w=125.0,
            cur_pl1=65,
            cur_pl2=75,
            active_mode=True,
            gpu_ema=125.0,
            idle_streak=0,
            release_streak=2,
            cfg=cfg,
        )
        assert steady == {
            "action": "hold",
            "target_pl1": 65,
            "target_pl2": 75,
            "active_mode": True,
            "gpu_ema": 125.0,
            "idle_streak": 0,
            "release_streak": 0,
        }

        # 5. Idle exit requires 3 consecutive ticks at pstate >= 5 AND gpu_w < 95.0
        e1 = lp.evaluate_cross_load_step(
            pstate=5,
            gpu_w=94.9,
            cur_pl1=60,
            cur_pl2=60,
            active_mode=True,
            gpu_ema=120.0,
            idle_streak=0,
            release_streak=0,
            cfg=cfg,
        )
        assert e1["active_mode"] is True and e1["idle_streak"] == 1
        # pstate=4 even with low watts resets idle_streak to 0
        assert (
            lp.evaluate_cross_load_step(
                pstate=4,
                gpu_w=10.0,
                cur_pl1=60,
                cur_pl2=60,
                active_mode=True,
                gpu_ema=100.0,
                idle_streak=2,
                release_streak=0,
                cfg=cfg,
            )["idle_streak"]
            == 0
        )
        # gpu_w == 95.0 at pstate=5 resets idle_streak to 0
        assert (
            lp.evaluate_cross_load_step(
                pstate=5,
                gpu_w=95.0,
                cur_pl1=60,
                cur_pl2=60,
                active_mode=True,
                gpu_ema=100.0,
                idle_streak=2,
                release_streak=0,
                cfg=cfg,
            )["idle_streak"]
            == 0
        )
        # 3rd consecutive idle tick returns exact exit_active dict with release_streak=0
        ex = lp.evaluate_cross_load_step(
            pstate=5,
            gpu_w=20.0,
            cur_pl1=60,
            cur_pl2=60,
            active_mode=True,
            gpu_ema=20.0,
            idle_streak=2,
            release_streak=2,
            cfg=cfg,
        )
        assert ex == {
            "action": "exit_active",
            "target_pl1": 65,
            "target_pl2": 75,
            "active_mode": False,
            "gpu_ema": 20.0,
            "idle_streak": 3,
            "release_streak": 0,
        }
