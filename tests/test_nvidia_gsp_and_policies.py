import ctypes
import errno
import os
import socket
import struct
import subprocess
import pytest

import bin.legion_power as lp


class FakeNvidiaRM:
    """Deterministic in-memory simulator for /dev/nvidiactl RM alloc/control/free ioctls."""

    def __init__(
        self,
        *,
        initial_pstate: int = 1,
        verify_pstate: int | None = None,
        client_via_buf: bool = False,
        client_handle: int = 0xC1D00001,
        fail_stage: str | None = None,
        fail_code: int = 0x56,
        raise_on_free: bool = False,
    ):
        self.pstate = initial_pstate
        self.verify_pstate = verify_pstate
        self.client_via_buf = client_via_buf
        self.client_handle = client_handle
        self.fail_stage = fail_stage
        self.fail_code = fail_code
        self.raise_on_free = raise_on_free
        self.calls: list[tuple] = []
        self.get_count = 0
        self.freed_handles: list[tuple[int, int, int]] = []

    def ioctl(self, fd: int, req: int, buf: bytearray) -> int:
        assert fd == 101
        if req == lp._NV_ESC_RM_ALLOC_NVOS21:
            h_root, h_parent, h_new, h_class, p_parms, params_sz, status_in = struct.unpack("<IIIIQII", buf)
            self.calls.append(("ALLOC", h_root, h_parent, h_new, h_class, params_sz))
            assert params_sz == 0
            assert status_in == 0
            assert p_parms != 0
            if h_class == lp._NV01_ROOT_CLIENT:
                assert (h_root, h_parent, h_new) == (0, 0, 0)
                assert ctypes.c_uint32.from_address(p_parms).value == 0
                if self.fail_stage == "alloc_client":
                    struct.pack_into("<I", buf, 28, self.fail_code)
                    return 0
                if self.client_via_buf:
                    struct.pack_into("<I", buf, 8, self.client_handle)
                else:
                    ctypes.c_uint32.from_address(p_parms).value = self.client_handle
                struct.pack_into("<I", buf, 28, 0)
            elif h_class == lp._NV01_DEVICE_0:
                assert (h_root, h_parent, h_new) == (self.client_handle, self.client_handle, lp._NV_HANDLE_DEVICE)
                assert all(b == 0 for b in (ctypes.c_ubyte * 256).from_address(p_parms))
                st = self.fail_code if self.fail_stage == "alloc_device" else 0
                struct.pack_into("<I", buf, 28, st)
            elif h_class == lp._NV20_SUBDEVICE_0:
                assert (h_root, h_parent, h_new) == (
                    self.client_handle,
                    lp._NV_HANDLE_DEVICE,
                    lp._NV_HANDLE_SUBDEVICE,
                )
                assert all(b == 0 for b in (ctypes.c_ubyte * 64).from_address(p_parms))
                st = self.fail_code if self.fail_stage == "alloc_subdevice" else 0
                struct.pack_into("<I", buf, 28, st)
            else:
                raise AssertionError(f"Unexpected RM class {h_class:#x}")
            return 0

        if req == lp._NV_ESC_RM_CONTROL:
            h_client, h_obj, cmd, flags, p_parms, params_sz, status_in = struct.unpack("<IIIIQII", buf)
            self.calls.append(("CTRL", h_client, h_obj, cmd, flags, params_sz))
            assert h_client == self.client_handle
            assert flags == 0
            assert status_in == 0
            if cmd == lp._NV0000_CTRL_CMD_GPU_ATTACH_IDS:
                assert h_obj == self.client_handle
                assert params_sz == 132
                arr = (ctypes.c_uint32 * 33).from_address(p_parms)
                assert arr[0] == 0x0000FFFF
                assert all(arr[i] == 0xFFFFFFFF for i in range(1, 33))
                st = self.fail_code if self.fail_stage == "attach" else 0
                struct.pack_into("<I", buf, 28, st)
            elif cmd == lp._NV2080_CTRL_CMD_PERF_GET_POWERSTATE:
                assert h_obj == lp._NV_HANDLE_SUBDEVICE
                assert params_sz == 4
                assert ctypes.c_uint32.from_address(p_parms).value == 0xFFFFFFFF
                self.get_count += 1
                if self.get_count == 1 and self.fail_stage == "get":
                    struct.pack_into("<I", buf, 28, self.fail_code)
                    return 0
                if self.get_count == 2 and self.fail_stage == "verify":
                    struct.pack_into("<I", buf, 28, self.fail_code)
                    return 0
                val = self.pstate if (self.get_count == 1 or self.verify_pstate is None) else self.verify_pstate
                ctypes.c_uint32.from_address(p_parms).value = val
                struct.pack_into("<I", buf, 28, 0)
            elif cmd == lp._NV2080_CTRL_CMD_PERF_SET_POWERSTATE:
                assert h_obj == lp._NV_HANDLE_SUBDEVICE
                assert params_sz == 4
                if self.fail_stage == "set":
                    struct.pack_into("<I", buf, 28, self.fail_code)
                    return 0
                self.pstate = ctypes.c_uint32.from_address(p_parms).value
                struct.pack_into("<I", buf, 28, 0)
            else:
                raise AssertionError(f"Unexpected RM control cmd {cmd:#x}")
            return 0

        if req == lp._NV_ESC_RM_FREE:
            h_root, h_parent, h_old, status_in = struct.unpack("<IIII", buf)
            assert status_in == 0
            self.freed_handles.append((h_root, h_parent, h_old))
            if self.raise_on_free:
                raise OSError(errno.EINVAL, "free err")
            struct.pack_into("<I", buf, 12, 0)
            return 0

        raise AssertionError(f"Unexpected ioctl {req:#x}")


class TestNvidiaGspPowerSourceSync:
    def test_nv_iowr_power_guard_config_and_labels(self, monkeypatch):
        # Call _nv_iowr directly so mutmut maps coverage to x__nv_iowr
        assert lp._nv_iowr(0x29, 16) == ((3 << 30) | (16 << 16) | (ord("F") << 8) | 0x29)
        assert lp._nv_iowr(0x2A, 32) == ((3 << 30) | (32 << 16) | (ord("F") << 8) | 0x2A)
        assert lp._nv_iowr(0x00, 0) == ((3 << 30) | (ord("F") << 8))
        assert lp._NV_ESC_RM_FREE == lp._nv_iowr(0x29, 16)
        assert lp._NV_ESC_RM_CONTROL == lp._nv_iowr(0x2A, 32)
        assert lp._NV_ESC_RM_ALLOC_NVOS21 == lp._nv_iowr(0x2B, 32)
        assert lp._nv_power_state_label(0) == "ac"
        assert lp._nv_power_state_label(1) == "battery"
        assert lp._nv_power_state_label(7) == "unknown(7)"

        # get_power_guard_config: cfg=None delegates to load_config(), bounds [80, 175], invalid fallback 140
        monkeypatch.setattr(
            lp,
            "load_config",
            lambda: ({"power_guard": {"promote_low_power_on_ac": 0, "min_perf_tgp_w": 155}}, None),
        )
        assert lp.get_power_guard_config(None) == {"promote_low_power_on_ac": False, "min_perf_tgp_w": 155}
        assert lp.get_power_guard_config("bad") == {"promote_low_power_on_ac": True, "min_perf_tgp_w": 140}  # type: ignore[arg-type]
        assert lp.get_power_guard_config({"power_guard": {"min_perf_tgp_w": "bad"}}) == {
            "promote_low_power_on_ac": True,
            "min_perf_tgp_w": 140,
        }
        assert lp.get_power_guard_config({"power_guard": {"min_perf_tgp_w": 79}})["min_perf_tgp_w"] == 80
        assert lp.get_power_guard_config({"power_guard": {"min_perf_tgp_w": 80}})["min_perf_tgp_w"] == 80
        assert lp.get_power_guard_config({"power_guard": {"min_perf_tgp_w": 175}})["min_perf_tgp_w"] == 175
        assert lp.get_power_guard_config({"power_guard": {"min_perf_tgp_w": 176}})["min_perf_tgp_w"] == 175

    def test_sync_skips_d3cold_missing_and_unwritable_devices(self, monkeypatch):
        opened = []
        monkeypatch.setattr(lp.os, "open", lambda *a: opened.append(a) or 101)
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: True)

        r = lp.sync_nvidia_power_source(ac_online=True)
        assert r == {"checked": False, "ok": True, "changed": False, "expected": "ac", "reason": "d3cold"}
        assert opened == []

        r_bat = lp.sync_nvidia_power_source(ac_online=False)
        assert r_bat == {"checked": False, "ok": True, "changed": False, "expected": "battery", "reason": "d3cold"}

        # allow_wake=True bypasses D3cold gate and checks BOTH ctl_path and dev_path existence
        for existing in ("/dev/nvidiactl", "/dev/nvidia0"):
            monkeypatch.setattr(lp.os.path, "exists", lambda p, ex=existing: p == ex)
            assert lp.sync_nvidia_power_source(ac_online=True, allow_wake=True) == {
                "checked": False,
                "ok": False,
                "changed": False,
                "expected": "ac",
                "reason": "device_unavailable",
            }

        # Checks os.R_OK | os.W_OK on BOTH ctl_path and dev_path
        monkeypatch.setattr(lp.os.path, "exists", lambda p: p in ("/dev/nvidiactl", "/dev/nvidia0"))
        for allowed in ("/dev/nvidiactl", "/dev/nvidia0"):
            monkeypatch.setattr(
                lp.os,
                "access",
                lambda p, mode, al=allowed: p == al and mode == (os.R_OK | os.W_OK),
            )
            assert lp.sync_nvidia_power_source(ac_online=True, allow_wake=True) == {
                "checked": False,
                "ok": False,
                "changed": False,
                "expected": "ac",
                "reason": "permission_denied",
            }

    def test_sync_transitions_and_all_failure_modes_clean_up_handles(self, monkeypatch):
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: False)
        monkeypatch.setattr(lp.os.path, "exists", lambda p: p in ("/dev/nvidiactl", "/dev/nvidia0"))
        monkeypatch.setattr(
            lp.os,
            "access",
            lambda p, mode: p in ("/dev/nvidiactl", "/dev/nvidia0") and mode == (os.R_OK | os.W_OK),
        )

        def run_with_rm(rm: FakeNvidiaRM, ac_online: bool | None = True, close_raises: bool = False):
            closed: list[int] = []
            open_calls: list[tuple[str, int]] = []
            fd_map = {"/dev/nvidiactl": 101, "/dev/nvidia0": 102}

            def fake_open(p: str, fl: int) -> int:
                assert fl == (os.O_RDWR | os.O_CLOEXEC)
                open_calls.append((p, fl))
                return fd_map[p]

            def fake_close(fd: int) -> None:
                closed.append(fd)
                if close_raises:
                    raise OSError(errno.EBADF, "bad fd")

            with monkeypatch.context() as m:
                m.setattr(lp.os, "open", fake_open)
                m.setattr(lp.os, "close", fake_close)
                m.setattr(lp.fcntl, "ioctl", rm.ioctl)
                res = lp.sync_nvidia_power_source(ac_online=ac_online)
            assert open_calls == [
                ("/dev/nvidiactl", os.O_RDWR | os.O_CLOEXEC),
                ("/dev/nvidia0", os.O_RDWR | os.O_CLOEXEC),
            ]
            return res, closed

        # 1. Battery (1) -> AC (0) heals desync and frees client + closes both FDs
        rm1 = FakeNvidiaRM(initial_pstate=1)
        res1, closed1 = run_with_rm(rm1, ac_online=True)
        assert res1 == {
            "checked": True,
            "ok": True,
            "changed": True,
            "before": "battery",
            "after": "ac",
            "expected": "ac",
        }
        assert rm1.pstate == 0
        assert rm1.freed_handles == [(0xC1D00001, 0xC1D00001, 0xC1D00001)]
        assert closed1 == [102, 101]

        # 2. AC (0) -> Battery (1) and Battery (1) -> AC (0) when ac_online=None delegates to is_ac_online()
        monkeypatch.setattr(lp, "is_ac_online", lambda: False)
        rm2 = FakeNvidiaRM(initial_pstate=0, client_via_buf=True, raise_on_free=True)
        res2, closed2 = run_with_rm(rm2, ac_online=None, close_raises=True)
        assert res2 == {
            "checked": True,
            "ok": True,
            "changed": True,
            "before": "ac",
            "after": "battery",
            "expected": "battery",
        }
        assert closed2 == [102, 101]

        monkeypatch.setattr(lp, "is_ac_online", lambda: True)
        rm2_ac = FakeNvidiaRM(initial_pstate=1)
        res2_ac, _ = run_with_rm(rm2_ac, ac_online=None)
        assert res2_ac["expected"] == "ac" and res2_ac["after"] == "ac"

        # 2b. Smallest non-zero client handle (1) is still freed
        rm_one = FakeNvidiaRM(initial_pstate=1, client_handle=1)
        res_one, _ = run_with_rm(rm_one, ac_online=True)
        assert res_one["ok"] is True
        assert rm_one.freed_handles == [(1, 1, 1)]

        # 3. Already matched -> no SET_POWERSTATE issued
        rm_match = FakeNvidiaRM(initial_pstate=0)
        res_m, _ = run_with_rm(rm_match, ac_online=True)
        assert res_m == {"checked": True, "ok": True, "changed": False, "before": "ac", "after": "ac", "expected": "ac"}
        assert not any(c[0] == "CTRL" and c[3] == lp._NV2080_CTRL_CMD_PERF_SET_POWERSTATE for c in rm_match.calls)

        # 4. Failure stages: alloc_client, null client, attach, alloc_device, alloc_subdevice, get, set, verify, mismatch
        rm_ac_fail = FakeNvidiaRM(fail_stage="alloc_client", fail_code=0x1F)
        r_ac, c_ac = run_with_rm(rm_ac_fail, True)
        assert r_ac == {
            "checked": False,
            "ok": False,
            "changed": False,
            "expected": "ac",
            "reason": "rm_alloc_client_failed:0x1f",
        }
        assert rm_ac_fail.freed_handles == [] and c_ac == [102, 101]

        rm_null = FakeNvidiaRM(client_handle=0)
        r_null, _ = run_with_rm(rm_null, True)
        assert r_null == {
            "checked": False,
            "ok": False,
            "changed": False,
            "expected": "ac",
            "reason": "rm_alloc_client_null",
        }
        assert rm_null.freed_handles == []

        for stage, code_val, expected_prefix in (
            ("attach", 0x80000056, "rm_attach_failed:0x80000056"),
            ("alloc_device", 0x56, "rm_alloc_device_failed:0x56"),
            ("alloc_subdevice", 0x56, "rm_alloc_subdevice_failed:0x56"),
            ("get", 0x56, "rm_get_powerstate_failed:0x56"),
        ):
            rm_err = FakeNvidiaRM(fail_stage=stage, fail_code=code_val)
            r_err, c_err = run_with_rm(rm_err, True)
            assert r_err == {
                "checked": False,
                "ok": False,
                "changed": False,
                "expected": "ac",
                "reason": expected_prefix,
            }
            assert len(rm_err.freed_handles) == 1 and c_err == [102, 101]

        rm_set = FakeNvidiaRM(initial_pstate=1, fail_stage="set", fail_code=0x11)
        r_set, _ = run_with_rm(rm_set, True)
        assert r_set == {
            "checked": True,
            "ok": False,
            "changed": False,
            "before": "battery",
            "after": "battery",
            "expected": "ac",
            "reason": "rm_set_powerstate_failed:0x11",
        }

        rm_ver = FakeNvidiaRM(initial_pstate=1, fail_stage="verify", fail_code=0x1A)
        r_ver, _ = run_with_rm(rm_ver, True)
        assert r_ver == {
            "checked": True,
            "ok": False,
            "changed": False,
            "before": "battery",
            "after": "battery",
            "expected": "ac",
            "reason": "rm_verify_powerstate_failed:0x1a",
        }

        # Verify distinct after_label (verify_pstate=2 -> "unknown(2)" != "battery")
        rm_mis = FakeNvidiaRM(initial_pstate=1, verify_pstate=2)
        r_mis, _ = run_with_rm(rm_mis, True)
        assert r_mis == {
            "checked": True,
            "ok": False,
            "changed": False,
            "before": "battery",
            "after": "unknown(2)",
            "expected": "ac",
            "reason": "readback_mismatch",
        }

        # 5. OSError on second open (dev_path) after ctl_fd opened: closes ctl_fd WITHOUT calling ioctl RM_FREE!
        closed_partial: list[int] = []
        ioctl_called: list[int] = []
        with monkeypatch.context() as m:
            m.setattr(
                lp.os,
                "open",
                lambda p, fl: 101 if p == "/dev/nvidiactl" else (_ for _ in ()).throw(OSError("raw dev err")),
            )
            m.setattr(lp.os, "close", lambda fd: closed_partial.append(fd))
            m.setattr(lp.fcntl, "ioctl", lambda fd, req, buf: ioctl_called.append(req) or 0)
            r_io_raw = lp.sync_nvidia_power_source(ac_online=True)
        assert r_io_raw == {
            "checked": False,
            "ok": False,
            "changed": False,
            "expected": "ac",
            "reason": "io_error:raw dev err",
        }
        assert ioctl_called == [] and closed_partial == [101]

        # OSError with numeric errno on first open
        with monkeypatch.context() as m:
            m.setattr(lp.os, "open", lambda *_a: (_ for _ in ()).throw(OSError(errno.ENODEV, "no dev")))
            r_io = lp.sync_nvidia_power_source(ac_online=True)
            assert r_io["ok"] is False and r_io["reason"] == f"io_error:{errno.ENODEV}"


class TestTgpGuardAndDaemonPolicies:
    def test_enforced_limit_and_powerd_resync_helpers(self, monkeypatch):
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: True)
        assert lp.get_nvidia_enforced_power_limit_w() is None

        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: False)
        monkeypatch.setattr(lp.shutil, "which", lambda cmd: None if cmd == "nvidia-smi" else "/bad")
        assert lp.get_nvidia_enforced_power_limit_w() is None

        monkeypatch.setattr(lp.shutil, "which", lambda cmd: "/usr/bin/nvidia-smi" if cmd == "nvidia-smi" else None)
        smi_calls = []

        def fake_smi_run(cmd, **kw):
            smi_calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, stdout=" 175.00 \n 60.00 \n", stderr="")

        monkeypatch.setattr(lp.subprocess, "run", fake_smi_run)
        assert lp.get_nvidia_enforced_power_limit_w() == 175.0
        assert smi_calls[0] == (
            ["/usr/bin/nvidia-smi", "--query-gpu=enforced.power.limit", "--format=csv,noheader,nounits"],
            {"capture_output": True, "text": True, "timeout": 2.0, "check": False},
        )

        for rc, out in ((1, "175.00\n"), (0, None), (0, "   \n"), (0, "[N/A]\n"), (0, "nan\n"), (0, "inf\n")):
            monkeypatch.setattr(
                lp.subprocess, "run", lambda cmd, rc=rc, out=out, **kw: subprocess.CompletedProcess(cmd, rc, out, "")
            )
            assert lp.get_nvidia_enforced_power_limit_w() is None

        monkeypatch.setattr(
            lp.subprocess,
            "run",
            lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 2.0)),
        )
        assert lp.get_nvidia_enforced_power_limit_w() is None

        # trigger_nvidia_powerd_resync
        monkeypatch.setattr(lp, "is_ac_online", lambda: False)
        assert lp.trigger_nvidia_powerd_resync() is False

        monkeypatch.setattr(lp, "is_ac_online", lambda: True)
        # Missing systemctl binary -> False
        monkeypatch.setattr(lp.shutil, "which", lambda cmd: None if cmd == "systemctl" else "/bad")
        assert lp.trigger_nvidia_powerd_resync() is False

        monkeypatch.setattr(lp.shutil, "which", lambda cmd: "/usr/bin/systemctl" if cmd == "systemctl" else None)
        seen_sys = []

        def fake_sys_run(cmd, **kw):
            seen_sys.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(lp.subprocess, "run", fake_sys_run)
        assert lp.trigger_nvidia_powerd_resync() is True
        assert seen_sys[0] == (
            ["/usr/bin/systemctl", "--no-ask-password", "start", "--no-block", "nvidia-powerd-resync.timer"],
            {"capture_output": True, "text": True, "timeout": 2.0, "check": False},
        )

        monkeypatch.setattr(lp.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "denied"))
        assert lp.trigger_nvidia_powerd_resync() is False
        monkeypatch.setattr(
            lp.subprocess,
            "run",
            lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 2.0)),
        )
        assert lp.trigger_nvidia_powerd_resync() is False

    def test_auto_promote_low_power_on_ac(self, tmp_path, monkeypatch):
        prof = tmp_path / "platform_profile"
        choices = tmp_path / "choices"
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_NODE", str(prof))
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_CHOICES_NODE", str(choices))

        monkeypatch.setattr(lp, "is_ac_online", lambda: False)
        assert lp.auto_promote_low_power_on_ac(cfg={}) == {"promoted": False, "reason": "disabled_or_battery"}

        monkeypatch.setattr(lp, "is_ac_online", lambda: True)
        assert lp.auto_promote_low_power_on_ac(cfg={"power_guard": {"promote_low_power_on_ac": False}}) == {
            "promoted": False,
            "reason": "disabled_or_battery",
        }
        assert lp.auto_promote_low_power_on_ac(cfg={}) == {"promoted": False, "reason": "sysfs_missing"}

        prof.write_text("performance\n")
        assert lp.auto_promote_low_power_on_ac(cfg={}) == {
            "promoted": False,
            "profile": "performance",
            "reason": "not_low_power",
        }

        # Read OSError on platform_profile -> read_error
        real_open = open
        with monkeypatch.context() as m:
            m.setattr("builtins.open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("read fail")))
            assert lp.auto_promote_low_power_on_ac(cfg={}) == {"promoted": False, "reason": "read_error"}

        prof.write_text(" low-power \n")
        choices.write_text("low-power performance\n")
        assert lp.auto_promote_low_power_on_ac(cfg={}) == {
            "promoted": False,
            "profile": "low-power",
            "reason": "balanced_unsupported",
        }

        # OSError reading choices is ignored and proceeds to write check
        choices.write_text("low-power balanced performance\n")
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: (mode == os.W_OK) and False)
            assert lp.auto_promote_low_power_on_ac(cfg={}) == {
                "promoted": False,
                "profile": "low-power",
                "reason": "permission_denied",
            }

        # Write OSError returns write_error:<msg>
        def fail_write(path, mode="r", *a, **kw):
            if "w" in mode:
                raise OSError("ec busy")
            return real_open(path, mode, *a, **kw)

        with monkeypatch.context() as m:
            m.setattr("builtins.open", fail_write)
            assert lp.auto_promote_low_power_on_ac(cfg={}) == {
                "promoted": False,
                "profile": "low-power",
                "reason": "write_error:ec busy",
            }

        assert lp.auto_promote_low_power_on_ac(cfg={}) == {
            "promoted": True,
            "from": "low-power",
            "profile": "balanced",
        }
        assert prof.read_text() == "balanced"

    def test_verify_and_recover_gpu_tgp_two_tier_and_edge_cases(self, tmp_path, monkeypatch):
        prof = tmp_path / "platform_profile"
        prof.write_text("max-power\n")
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_NODE", str(prof))
        sleeps: list[float] = []
        monkeypatch.setattr(lp.time, "sleep", lambda s: sleeps.append(s))

        # Battery -> skip
        monkeypatch.setattr(lp, "is_ac_online", lambda: False)
        assert lp.verify_and_recover_gpu_tgp("performance", cfg={}) == {
            "checked": False,
            "ok": True,
            "recovered": False,
            "reason": "battery",
        }

        monkeypatch.setattr(lp, "is_ac_online", lambda: True)
        # Non-high-TGP profile skipped unless force_cycle=True
        assert lp.verify_and_recover_gpu_tgp("balanced", cfg={}) == {
            "checked": False,
            "ok": True,
            "recovered": False,
            "reason": "profile_not_high_tgp",
            "profile": "balanced",
        }

        # D3cold skipped even when force_cycle=True
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: True)
        assert lp.verify_and_recover_gpu_tgp("performance", cfg={}, force_cycle=True) == {
            "checked": False,
            "ok": True,
            "recovered": False,
            "reason": "d3cold",
            "profile": "performance",
        }

        # Already healthy at exact boundary (before_w == 160.0 with custom min_perf_tgp_w=160) on max-power
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: False)
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: 160.0)
        ps_args = []
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=False: ps_args.append(ac_online)
            or {"checked": True, "ok": True, "changed": False, "before": "ac", "after": "ac"},
        )
        healthy = lp.verify_and_recover_gpu_tgp(None, cfg={"power_guard": {"min_perf_tgp_w": 160}})
        assert ps_args == [True]
        assert healthy == {
            "checked": True,
            "ok": True,
            "recovered": False,
            "power_source_synced": False,
            "enforced_w": 160.0,
            "min_tgp_w": 160,
            "profile": "max-power",
        }

        # before_w is None (e.g. nvidia-smi unavailable) and ps unchanged -> checked=False, ok=True
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: None)
        assert lp.verify_and_recover_gpu_tgp("performance", cfg={}) == {
            "checked": False,
            "ok": True,
            "recovered": False,
            "power_source_synced": False,
            "enforced_w": None,
            "min_tgp_w": 140,
            "profile": "performance",
        }

        # Tier 1: GSP sync lifts 60W -> None (transient) -> 140.0W (exact boundary) in 2 polls of 0.25s
        sleeps.clear()
        limits = iter([60.0, None, 140.0])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits))
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=True: {"checked": True, "ok": True, "changed": True, "before": "battery", "after": "ac"},
        )
        resync_called = []
        monkeypatch.setattr(lp, "trigger_nvidia_powerd_resync", lambda: resync_called.append(True) or True)
        tier1 = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert tier1 == {
            "checked": True,
            "ok": True,
            "recovered": True,
            "power_source_synced": True,
            "power_source_before": "battery",
            "power_source_after": "ac",
            "cycled": False,
            "resync_triggered": False,
            "before_w": 60.0,
            "after_w": 140.0,
            "min_tgp_w": 140,
            "profile": "performance",
        }
        assert sleeps == [0.25, 0.25]
        assert resync_called == []

        # Tier 1: when before_w is None, transient 60.0W on poll 1 must NOT return early before lifting to 175.0W on poll 2
        limits_none_then_low = iter([None, 60.0, 175.0])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits_none_then_low))
        t1_wait = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert t1_wait["ok"] is True and t1_wait["after_w"] == 175.0

        # Tier 1: when before_w is None and after_ps_w is None (smi absent), GSP sync returns recovered immediately
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: None)
        t1_none = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert t1_none["ok"] is True and t1_none["recovered"] is True and t1_none["after_w"] is None

        # Tier 1: GPU enters D3cold mid-poll -> returns ok=True, after_w=None immediately
        d3_seq = iter([False, False, True])
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: next(d3_seq))
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: 60.0)
        t1_d3 = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert t1_d3["ok"] is True and t1_d3["recovered"] is True and t1_d3["after_w"] is None
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: False)

        # Tier 1 exhausted (5 x 0.25s still 139.9W < 140W) -> falls through to Tier 2 cycle + resync!
        sleeps.clear()
        limits_exhaust = iter([60.0, 139.9, 139.9, 139.9, 139.9, 139.9, 175.0])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits_exhaust))
        hook_events: list[bool] = []
        written_profiles: list[str] = []

        class RecordingProfile:
            def __init__(self, path, mode="r", *_a, **_kw):
                assert path == str(prof) and mode == "w"

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                pass

            def write(self, val):
                written_profiles.append(val)

        with monkeypatch.context() as m:
            m.setattr("builtins.open", RecordingProfile)
            t2 = lp.verify_and_recover_gpu_tgp("performance", cfg={}, on_internal_cycle=hook_events.append)
        assert t2 == {
            "checked": True,
            "ok": True,
            "recovered": True,
            "power_source_synced": True,
            "power_source_before": "battery",
            "power_source_after": "ac",
            "cycled": True,
            "resync_triggered": True,
            "before_w": 60.0,
            "after_w": 175.0,
            "min_tgp_w": 140,
            "profile": "performance",
        }
        assert sleeps == [0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.4]
        assert written_profiles == ["balanced", "performance"]
        assert hook_events == [True, False]

        # Tier 2: cycled=True alone (ps_changed=False, resync_triggered=False) marks recovered=True and after_w==140.0 is ok=True
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=True: {"checked": True, "ok": True, "changed": False, "before": "ac", "after": "ac"},
        )
        monkeypatch.setattr(lp, "trigger_nvidia_powerd_resync", lambda: False)
        limits_cycle_only = iter([60.0, 140.0])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits_cycle_only))
        with monkeypatch.context() as m:
            m.setattr("builtins.open", RecordingProfile)
            t2_cycled_only = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert t2_cycled_only["ok"] is True and t2_cycled_only["recovered"] is True
        assert t2_cycled_only["cycled"] is True and t2_cycled_only["resync_triggered"] is False

        # Tier 2: unwritable platform_profile leaves cycled=False; transient None after_w when before_w=60.0 & awake is ok=False
        limits_unwritable = iter([60.0, None])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits_unwritable))
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: False)
            t2_no_perm = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert t2_no_perm["cycled"] is False and t2_no_perm["ok"] is False and t2_no_perm["recovered"] is False

        # Tier 2: if GPU enters D3cold right after Tier-2 resync (before_w=60.0, after_w=None), ok_now is True
        d3_tier2 = iter([False, True])
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: next(d3_tier2))
        limits_d3_t2 = iter([60.0, None])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits_d3_t2))
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: False)
            t2_d3 = lp.verify_and_recover_gpu_tgp("performance", cfg={})
        assert t2_d3["ok"] is True
        monkeypatch.setattr(lp, "is_nvidia_gpu_suspended", lambda: False)

        # Tier 2 write OSError still resets on_internal_cycle(False), sets cycled=False, and reports ok=False if still 60W
        hook_err: list[bool] = []
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=True: {"checked": True, "ok": False, "changed": False, "before": "ac", "after": "ac"},
        )
        monkeypatch.setattr(lp, "trigger_nvidia_powerd_resync", lambda: False)
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: 60.0)
        with monkeypatch.context() as m:
            m.setattr("builtins.open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ec err")))
            t2_fail = lp.verify_and_recover_gpu_tgp("performance", cfg={}, on_internal_cycle=hook_err.append)
        assert t2_fail["ok"] is False and t2_fail["recovered"] is False and t2_fail["cycled"] is False
        assert hook_err == [True, False]

        # force_cycle=True on performance with unreadable enforced limit before (None) but 60W after is NOT ok
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=True: {"checked": True, "ok": True, "changed": False, "before": "ac", "after": "ac"},
        )
        limits_fc = iter([None, 60.0])
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: next(limits_fc))
        fc_perf = lp.verify_and_recover_gpu_tgp("performance", cfg={}, force_cycle=True)
        assert fc_perf["ok"] is False and fc_perf["before_w"] is None and fc_perf["after_w"] == 60.0
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=True: {"checked": True, "ok": False, "changed": False, "before": "ac", "after": "ac"},
        )
        monkeypatch.setattr(lp, "get_nvidia_enforced_power_limit_w", lambda: 60.0)

        # force_cycle=True on "balanced" never cycles platform_profile and reflects ps_res["ok"]
        bal_fail = lp.verify_and_recover_gpu_tgp("balanced", cfg={}, force_cycle=True)
        assert bal_fail["ok"] is False and bal_fail["cycled"] is False
        monkeypatch.setattr(
            lp,
            "sync_nvidia_power_source",
            lambda ac_online=True: {"checked": True, "ok": True, "changed": False, "before": "ac", "after": "ac"},
        )
        bal_ok = lp.verify_and_recover_gpu_tgp("balanced", cfg={}, force_cycle=True)
        assert bal_ok["ok"] is True and bal_ok["cycled"] is False

    def test_send_daemon_ipc_datagram_and_socket_cleanup(self, monkeypatch):
        sock_path = f"/tmp/legion-test-{os.getpid()}.sock"
        monkeypatch.setattr(lp, "IPC_SOCKET_PATH", sock_path)
        assert lp.send_daemon_ipc("sync_rapl") is False

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            srv.bind(sock_path)
            assert lp.send_daemon_ipc("sync_rapl") is True
            assert srv.recv(64) == b"sync_rapl"
        finally:
            srv.close()
            if os.path.exists(sock_path):
                os.unlink(sock_path)

        # Verifies setblocking(False), OSError handling on sendto, and close() cleanup
        monkeypatch.setattr(lp.os.path, "exists", lambda p: True)
        events = []

        class FailingSock:
            def setblocking(self, flag):
                events.append(("blocking", flag))

            def sendto(self, data, addr):
                events.append(("sendto", data, addr))
                raise OSError(errno.EAGAIN, "full")

            def close(self):
                events.append(("close",))
                raise OSError(errno.EBADF, "close err")

        monkeypatch.setattr(lp.socket, "socket", lambda fam, typ: FailingSock())
        assert lp.send_daemon_ipc("ping") is False
        assert events == [("blocking", False), ("sendto", b"ping", sock_path), ("close",)]

        # socket() constructor raising OSError leaves sock=None and returns False cleanly
        monkeypatch.setattr(lp.socket, "socket", lambda fam, typ: (_ for _ in ()).throw(OSError("no sock")))
        assert lp.send_daemon_ipc("ping") is False

    def test_power_event_hotkey_and_numlock_policies(self):
        # 1. evaluate_power_event_policy across ALL sources (UEVENT, INIT, PROFILE, IPC, S3_RESUME)
        assert lp.evaluate_power_event_policy("UEVENT", True, True) == {
            "skip_redundant_uevent": True,
            "ac_changed": False,
            "ac_became_online": False,
            "should_auto_promote": False,
            "force_restart_crossload": False,
            "should_sync_gpu_source": False,
            "should_schedule_tgp_guard": False,
            "needs_post_s3_followup": False,
        }
        assert lp.evaluate_power_event_policy("UEVENT", None, True) == {
            "skip_redundant_uevent": False,
            "ac_changed": False,
            "ac_became_online": False,
            "should_auto_promote": False,
            "force_restart_crossload": False,
            "should_sync_gpu_source": False,
            "should_schedule_tgp_guard": False,
            "needs_post_s3_followup": False,
        }
        assert lp.evaluate_power_event_policy("UEVENT", False, True) == {
            "skip_redundant_uevent": False,
            "ac_changed": True,
            "ac_became_online": True,
            "should_auto_promote": True,
            "force_restart_crossload": False,
            "should_sync_gpu_source": True,
            "should_schedule_tgp_guard": True,
            "needs_post_s3_followup": False,
        }
        assert lp.evaluate_power_event_policy("UEVENT", True, False) == {
            "skip_redundant_uevent": False,
            "ac_changed": True,
            "ac_became_online": False,
            "should_auto_promote": False,
            "force_restart_crossload": False,
            "should_sync_gpu_source": True,
            "should_schedule_tgp_guard": True,
            "needs_post_s3_followup": False,
        }
        for explicit_src in ("PROFILE", "IPC"):
            assert lp.evaluate_power_event_policy(explicit_src, True, True) == {
                "skip_redundant_uevent": False,
                "ac_changed": False,
                "ac_became_online": False,
                "should_auto_promote": False,
                "force_restart_crossload": True,
                "should_sync_gpu_source": True,
                "should_schedule_tgp_guard": True,
                "needs_post_s3_followup": False,
            }
        assert lp.evaluate_power_event_policy("INIT", None, True) == {
            "skip_redundant_uevent": False,
            "ac_changed": False,
            "ac_became_online": False,
            "should_auto_promote": False,
            "force_restart_crossload": True,
            "should_sync_gpu_source": True,
            "should_schedule_tgp_guard": False,
            "needs_post_s3_followup": False,
        }
        assert lp.evaluate_power_event_policy("S3_RESUME", True, True) == {
            "skip_redundant_uevent": False,
            "ac_changed": False,
            "ac_became_online": False,
            "should_auto_promote": True,
            "force_restart_crossload": True,
            "should_sync_gpu_source": True,
            "should_schedule_tgp_guard": True,
            "needs_post_s3_followup": True,
        }
        assert lp.evaluate_power_event_policy("S3_RESUME", False, False) == {
            "skip_redundant_uevent": False,
            "ac_changed": False,
            "ac_became_online": False,
            "should_auto_promote": False,
            "force_restart_crossload": True,
            "should_sync_gpu_source": True,
            "should_schedule_tgp_guard": True,
            "needs_post_s3_followup": True,
        }

        # 2. classify_vpc_hotkey_press
        assert lp.classify_vpc_hotkey_press(562, 0x0110) == "fn_r"
        assert lp.classify_vpc_hotkey_press(240, 0x012C) == "fn_l"
        assert lp.classify_vpc_hotkey_press(240, 0x012B) == "fn_l"
        for bad_sc in (0x0000, 0x0118, 0x0119, 0x011A, 0x0120, 0x0125, 0x0126):
            assert lp.classify_vpc_hotkey_press(240, bad_sc) is None
        assert lp.classify_vpc_hotkey_press(618, 0) == "fn_n"
        assert lp.classify_vpc_hotkey_press(240, 0x012A) == "fn_n"

        # 3. NumLock kcminputrc & transient window policy (including 0.0 < last_wake_ts <= 1.0!)
        assert lp.numlock_kcminputrc_value(True) == "0"
        assert lp.numlock_kcminputrc_value(False) == "1"

        base_kw = dict(
            shutting_down=False,
            sleeping_or_idle=False,
            in_s3_sleep=False,
            in_s3_resume_window=False,
            last_wake_ts=10.0,
            now_monotonic=14.0,
            session_locked=False,
            graphical_session_active=True,
        )
        assert lp.should_persist_numlock_state(**base_kw) is True
        assert lp.should_persist_numlock_state(**{**base_kw, "last_wake_ts": 0.0, "now_monotonic": 1.0}) is True
        assert lp.should_persist_numlock_state(**{**base_kw, "last_wake_ts": 0.5, "now_monotonic": 2.0}) is False
        assert lp.should_persist_numlock_state(**{**base_kw, "now_monotonic": 13.99}) is False
        for flag in ("shutting_down", "sleeping_or_idle", "in_s3_sleep", "in_s3_resume_window", "session_locked"):
            assert lp.should_persist_numlock_state(**{**base_kw, flag: True}) is False
        assert lp.should_persist_numlock_state(**{**base_kw, "graphical_session_active": False}) is False
