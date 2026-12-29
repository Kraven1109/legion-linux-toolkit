import json
import os
import pytest

import bin.legion_display as ld


class TestPowerDevilTimeoutsParser:
    def test_defaults_when_rc_absent_or_empty(self):
        assert ld.parse_powerdevil_display_timeouts(None, "AC") == (300, 600)
        assert ld.parse_powerdevil_display_timeouts("", "Battery") == (120, 300)
        assert ld.parse_powerdevil_display_timeouts("", "LowBattery") == (60, 120)
        # Unknown profile falls back to Battery defaults
        assert ld.parse_powerdevil_display_timeouts(None, "Other") == (120, 300)

    def test_parses_active_section_ignores_comments_other_sections_and_invalid_ints(self):
        rc = """
        # Key before any section header must be ignored
        DimDisplayIdleTimeoutSec=10
        [AC][SuspendAndShutdown]
        DimDisplayIdleTimeoutSec=999

        [AC][Display]
        # DimDisplayWhenIdle=false
        NoEqualsLineIgnored
        DimDisplayIdleTimeoutSec = 120
        TurnOffDisplayIdleTimeoutSec = 300

        [Battery][Display]
        DimDisplayWhenIdle=false=extra
        DimDisplayIdleTimeoutSec=60
        TurnOffDisplayWhenIdle=TRUE
        TurnOffDisplayIdleTimeoutSec=180

        [LowBattery][Display]
        DimDisplayIdleTimeoutSec=not_a_number
        TurnOffDisplayWhenIdle=false
        TurnOffDisplayIdleTimeoutSec=bad_int
        """
        assert ld.parse_powerdevil_display_timeouts(rc, "AC") == (120, 300)
        assert ld.parse_powerdevil_display_timeouts(rc, "Battery") == (0, 180)
        assert ld.parse_powerdevil_display_timeouts(rc, "LowBattery") == (60, 0)

    def test_zero_or_negative_timeouts_and_explicit_true_false(self):
        rc = """
        [AC][Display]
        DimDisplayWhenIdle=true
        DimDisplayIdleTimeoutSec=0
        TurnOffDisplayWhenIdle=true
        TurnOffDisplayIdleTimeoutSec=-5
        """
        assert ld.parse_powerdevil_display_timeouts(rc, "AC") == (0, 0)

        rc_pos = """
        [AC][Display]
        DimDisplayWhenIdle=True
        DimDisplayIdleTimeoutSec=1
        TurnOffDisplayWhenIdle=True
        TurnOffDisplayIdleTimeoutSec=1
        """
        assert ld.parse_powerdevil_display_timeouts(rc_pos, "AC") == (1, 1)


class TestBrightnessHelpers:
    def test_brightness_tolerance_scales(self):
        assert ld.brightness_tolerance(0) == 1
        assert ld.brightness_tolerance(-10) == 1
        assert ld.brightness_tolerance(100) == 2
        assert ld.brightness_tolerance(20) == 1
        assert ld.brightness_tolerance(999) == 19
        assert ld.brightness_tolerance(1000) == 100
        assert ld.brightness_tolerance(10000) == 100
        assert ld.brightness_tolerance(20000) == 200

    def test_compute_dim_target_boundaries(self):
        assert ld.compute_dim_target(7000, 0) is None
        assert ld.compute_dim_target(7000, -100) is None
        # 7000 * 0.30 = 2100 (> 1500 floor), 7000 > 2100 + 500 -> 2100
        assert ld.compute_dim_target(7000, 10000) == 2100
        # 4000 * 0.30 = 1200 < 1500 floor -> target=1500; 4000 > 2000 -> 1500
        assert ld.compute_dim_target(4000, 10000) == 1500
        # Exact threshold: target=1500, margin=500 -> br=2000 is NOT > 2000 -> None; br=2001 -> 1500
        assert ld.compute_dim_target(2000, 10000) is None
        assert ld.compute_dim_target(2001, 10000) == 1500
        # 0..100 scale and minimal 0..1 scale
        assert ld.compute_dim_target(80, 100) == 24
        assert ld.compute_dim_target(20, 100) is None
        assert ld.compute_dim_target(1, 1) == 0


class TestExternalDimControllerStateMachine:
    def test_can_dim_now_state_matrix_blocks_dpms_off_s3_and_reprobe(self):
        ctrl = ld.ExternalDimController()
        base = dict(
            dpms_all_off=False,
            is_off_idle=False,
            in_s3_sleep=False,
            in_s3_resume_window=False,
            is_reprobing=False,
            powerdevil_inhibited=False,
            external_connected=True,
        )
        assert ctrl.can_dim_now(**base) is True

        # Every blocking condition independently prevents dimming
        for blocker in (
            "dpms_all_off",
            "is_off_idle",
            "in_s3_sleep",
            "in_s3_resume_window",
            "is_reprobing",
            "powerdevil_inhibited",
        ):
            assert ctrl.can_dim_now(**{**base, blocker: True}) is False
        assert ctrl.can_dim_now(**{**base, "external_connected": False}) is False

        # Already-dimmed state prevents re-dimming a dimmed display
        ctrl.saved["K-HDMI"] = (7000, 2100)
        assert ctrl.can_dim_now(**base) is False

    def test_can_restore_now_blocks_idle_sleep_reprobe_and_post_wake_grace(self):
        ctrl = ld.ExternalDimController()
        base = dict(
            is_dim_idle=False,
            dpms_all_off=False,
            is_off_idle=False,
            in_s3_sleep=False,
            is_reprobing=False,
            now_mono=101.2,
            post_wake_grace_until=101.2,
        )
        assert ctrl.can_restore_now(**base) is True
        assert ctrl.can_restore_now(**{**base, "now_mono": 101.19}) is False
        for blocker in ("is_dim_idle", "dpms_all_off", "is_off_idle", "in_s3_sleep", "is_reprobing"):
            assert ctrl.can_restore_now(**{**base, blocker: True}) is False

    def test_scenario_dpms_off_before_dim_timeout_never_poisons_brightness(self):
        """
        Reproduces the 09:16:41 -> 09:20:41 K-HDMI incident:
        Screen enters DPMS Off first (e.g., lockscreen WhenLocked=60s), then dim=300s fires 4m later.
        Controller MUST NOT dim external monitors while DPMS is already Off.
        """
        ctrl = ld.ExternalDimController()
        displays = [("display1", "K-HDMI", 7000, 10000)]
        base_dim_kw = dict(
            displays=displays,
            dpms_all_off=False,
            is_off_idle=False,
            in_s3_sleep=False,
            in_s3_resume_window=False,
            is_reprobing=False,
            powerdevil_inhibited=False,
            external_connected=True,
        )
        # Every blocking flag is forwarded through compute_dim_actions -> returns []
        for blocker in (
            "dpms_all_off",
            "is_off_idle",
            "in_s3_sleep",
            "in_s3_resume_window",
            "is_reprobing",
            "powerdevil_inhibited",
        ):
            assert ctrl.compute_dim_actions(**{**base_dim_kw, blocker: True}) == []
        assert ctrl.compute_dim_actions(**{**base_dim_kw, "external_connected": False}) == []
        assert ctrl.saved == {}
        assert ctrl.has_pending_work(100.0) is False

        # Dimming a brand-new label (not in recent_restores) works cleanly without KeyError
        fresh_actions = ctrl.compute_dim_actions(**base_dim_kw)
        assert fresh_actions == [("display1", "K-HDMI", 7000, 2100)]

    def test_scenario_dim_dpms_wake_hpd_blink_and_late_kwin_rollback_heal(self):
        """
        Full real-world sequence for any external monitor (DDC/CI or KWin software brightness):
          1. Idle while awake dims K-HDMI 7000 -> 2100 (and clears stale recent_restores).
          2. DPMS Off occurs; on wake, post_wake_grace blocks premature restore during HPD blink.
          3. Monitor temporarily vanishes (empty displays) -> saved state preserved.
          4. Monitor returns as a new DBus name (display0 instead of display1) at 2100 -> restored to 7000.
          5. 10s later, late HPD blink / PowerDevil restart reloads stale 2100 from kwinoutputconfig ->
             recent_restores rollback-heals it back to 7000!
          6. If user manually drags slider to 5000, rollback guard drops it and NEVER fights the user.
        """
        ctrl = ld.ExternalDimController(recent_ttl_s=30.0)
        ctrl.recent_restores["K-HDMI"] = (6000, 1800, 500.0)

        # Empty display list returns no dim actions
        assert (
            ctrl.compute_dim_actions(
                displays=[],
                dpms_all_off=False,
                is_off_idle=False,
                in_s3_sleep=False,
                in_s3_resume_window=False,
                is_reprobing=False,
                powerdevil_inhibited=False,
                external_connected=True,
            )
            == []
        )

        # 1. Dim two monitors where one is already dim (1800 -> skipped) and K-HDMI dims 7000 -> 2100
        dim_actions = ctrl.compute_dim_actions(
            displays=[("display1", "K-HDMI", 7000, 10000), ("display2", "DimMon", 1800, 10000)],
            dpms_all_off=False,
            is_off_idle=False,
            in_s3_sleep=False,
            in_s3_resume_window=False,
            is_reprobing=False,
            powerdevil_inhibited=False,
            external_connected=True,
        )
        assert dim_actions == [("display1", "K-HDMI", 7000, 2100)]
        assert ctrl.saved == {"K-HDMI": (7000, 2100)}
        assert "K-HDMI" not in ctrl.recent_restores

        # 2. During post-wake grace window -> restore blocked
        assert (
            ctrl.can_restore_now(
                is_dim_idle=False,
                dpms_all_off=False,
                is_off_idle=False,
                in_s3_sleep=False,
                is_reprobing=False,
                now_mono=100.5,
                post_wake_grace_until=101.2,
            )
            is False
        )

        # 3. Monitor momentarily unplugged during HPD blink -> saved preserved
        assert ctrl.plan_restore_actions([], now_mono=101.5) == []
        assert ctrl.saved == {"K-HDMI": (7000, 2100)}

        # 4. Monitor returns under swapped DBus handle display0 at 2100 -> plans restore
        plan1 = ctrl.plan_restore_actions([("display0", "K-HDMI", 2100, 10000)], now_mono=102.0)
        assert plan1 == [
            {
                "kind": "saved",
                "obj_name": "display0",
                "label": "K-HDMI",
                "orig_br": 7000,
                "dimmed_br": 2100,
                "cur_br": 2100,
                "tolerance": 100,
            }
        ]

        # Failed verification (reprobing / None / un-converged) MUST NOT clear saved!
        assert (
            ctrl.confirm_restore(
                "K-HDMI", verified_br=7000, orig_br=7000, dimmed_br=2100, tolerance=100, is_reprobing=True, now_mono=102.4
            )
            is False
        )
        assert (
            ctrl.confirm_restore(
                "K-HDMI", verified_br=None, orig_br=7000, dimmed_br=2100, tolerance=100, is_reprobing=False, now_mono=102.4
            )
            is False
        )
        assert (
            ctrl.confirm_restore(
                "K-HDMI", verified_br=6899, orig_br=7000, dimmed_br=2100, tolerance=100, is_reprobing=False, now_mono=102.4
            )
            is False
        )
        assert "K-HDMI" in ctrl.saved

        # Exact tolerance boundary (7000 - 100 = 6900) confirms and installs 30s rollback guard
        assert (
            ctrl.confirm_restore(
                "K-HDMI", verified_br=6900, orig_br=7000, dimmed_br=2100, tolerance=100, is_reprobing=False, now_mono=102.5
            )
            is True
        )
        assert ctrl.saved == {}
        assert ctrl.recent_restores == {"K-HDMI": (7000, 2100, 132.5)}
        assert ctrl.has_pending_work(112.0) is True

        # 5. Late HPD blink / PowerDevil restart reloads 2100 (or 2200 within tol=100) -> rollback_heal!
        heal = ctrl.plan_restore_actions([("display0", "K-HDMI", 2200, 10000)], now_mono=112.0)
        assert heal == [
            {
                "kind": "rollback_heal",
                "obj_name": "display0",
                "label": "K-HDMI",
                "orig_br": 7000,
                "dimmed_br": 2100,
                "cur_br": 2200,
                "tolerance": 100,
            }
        ]
        # Confirming a rollback_heal (when label is NOT in saved) refreshes TTL without KeyError
        assert (
            ctrl.confirm_restore(
                "K-HDMI", verified_br=7000, orig_br=7000, dimmed_br=2100, tolerance=100, is_reprobing=False, now_mono=112.5
            )
            is True
        )
        assert ctrl.recent_restores["K-HDMI"][2] == 142.5

        # Healthy within exact tolerance boundary (7000 + 100 = 7100) keeps rollback guard active
        assert ctrl.plan_restore_actions([("display0", "K-HDMI", 7100, 10000)], now_mono=113.0) == []
        assert "K-HDMI" in ctrl.recent_restores

        # Missing label in displays keeps rollback guard intact until TTL
        assert ctrl.plan_restore_actions([("display0", "OtherMon", 7000, 10000)], now_mono=114.0) == []
        assert "K-HDMI" in ctrl.recent_restores

        # 6. Manual user slider move to 5000 (not near 2100 and not near 7000) drops rollback guard cleanly
        assert ctrl.plan_restore_actions([("display0", "K-HDMI", 5000, 10000)], now_mono=115.0) == []
        assert ctrl.recent_restores == {}
        assert ctrl.has_pending_work(115.0) is False

    def test_plan_restore_matching_fallbacks_convergence_and_expiry(self):
        ctrl = ld.ExternalDimController(recent_ttl_s=30.0)
        # Two ambiguous unmatched saved entries MUST NOT both clobber target_dbus_name!
        ctrl.saved["OldLabel"] = (8000, 2400)
        ctrl.saved["Other"] = (6000, 1800)
        assert (
            ctrl.plan_restore_actions(
                [("display0", "NewLabel", 2400, 10000), ("display1", "Third", 5000, 10000)],
                now_mono=10.0,
                target_dbus_name="display0",
            )
            == []
        )

        # When Other matches display1 by exact label, target_dbus_name pointing to ALREADY-USED display1
        # must NOT match OldLabel onto display1; only unused display0 matches!
        p_used = ctrl.plan_restore_actions(
            [("display1", "Other", 1800, 10000), ("display0", "NewLabel", 2400, 10000), ("display2", "Extra", 5000, 10000)],
            now_mono=10.0,
            target_dbus_name="display1",
        )
        assert [(a["label"], a["obj_name"]) for a in p_used] == [("Other", "display1")]

        # When Other matches display1 by exact label, the single remaining OldLabel matches target_dbus_name=display0
        p_dbus = ctrl.plan_restore_actions(
            [("display0", "NewLabel", 2400, 10000), ("display1", "Other", 1800, 10000), ("display2", "Extra", 5000, 10000)],
            now_mono=10.0,
            target_dbus_name="display0",
        )
        assert [(a["label"], a["obj_name"]) for a in p_dbus] == [("Other", "display1"), ("OldLabel", "display0")]

        # Fallback 2: sole-remaining display match when target_dbus_name is empty or misses
        ctrl2 = ld.ExternalDimController(recent_ttl_s=30.0)
        ctrl2.saved["OldLabel"] = (8000, 2400)
        p_sole = ctrl2.plan_restore_actions([("display9", "RenamedMon", 2400, 10000)], now_mono=10.0)
        assert len(p_sole) == 1 and p_sole[0]["obj_name"] == "display9"
        # Two remaining displays with empty target_dbus_name (even if one is literally named 'XXXX') -> refuses to guess
        assert (
            ctrl2.plan_restore_actions(
                [("XXXX", "MonX", 2400, 10000), ("display9", "MonY", 2400, 10000)],
                now_mono=10.0,
            )
            == []
        )
        # Missing target_dbus_name among 2 remaining displays returns [] without StopIteration
        assert (
            ctrl2.plan_restore_actions(
                [("display8", "MonX", 2400, 10000), ("display9", "MonY", 2400, 10000)],
                now_mono=10.0,
                target_dbus_name="display_absent",
            )
            == []
        )

        # Already converged at orig_br (within tolerance) moves directly from saved -> recent_restores
        p_conv = ctrl2.plan_restore_actions([("display9", "RenamedMon", 7900, 10000)], now_mono=20.0)
        assert p_conv == []
        assert ctrl2.saved == {}
        assert ctrl2.recent_restores == {"OldLabel": (8000, 2400, 50.0)}

        # Multiple recent_restores entries: first is in saved (skipped via continue), second is missing from
        # displays (skipped via continue), third is rolled back -> third MUST still be healed!
        ctrl2.saved["OldLabel"] = (8000, 2400)
        ctrl2.recent_restores["AbsentMon"] = (6000, 1800, 50.0)
        ctrl2.recent_restores["ThirdMon"] = (5000, 1500, 50.0)
        p_multi = ctrl2.plan_restore_actions(
            [("display9", "OldLabel", 2400, 10000), ("display7", "ThirdMon", 1500, 10000)],
            now_mono=21.0,
        )
        assert [(a["kind"], a["label"]) for a in p_multi] == [("saved", "OldLabel"), ("rollback_heal", "ThirdMon")]

        # Exact TTL expiry boundary: exp <= now_mono prunes entry
        ctrl2.saved.clear()
        assert ctrl2.has_pending_work(49.99) is True
        assert ctrl2.has_pending_work(50.0) is False
        assert ctrl2.recent_restores == {}

    def test_export_import_and_tmpfs_persistence(self, tmp_path, monkeypatch):
        state_path = tmp_path / "run" / "dim_state.json"
        monkeypatch.setattr(ld, "DISPLAY_DIM_STATE_PATH", str(state_path))

        # Absent / invalid / non-dict file returns {}
        assert ld.read_display_dim_state() == {}
        ld.write_display_dim_state({})  # noop when absent

        ctrl = ld.ExternalDimController(recent_ttl_s=30.0)
        ctrl.recent_restores["MonA"] = (5000, 1500, 120.0)
        ctrl.recent_restores["MonExpired"] = (5000, 1500, 100.0)
        ctrl.recent_restores["MonB"] = (4000, 1200, 120.0)
        ctrl.saved["MonB"] = (7000, 2100)  # saved overrides older recent_restore for MonB

        exported = ctrl.export_persistent_entries(now_mono=100.0)
        assert exported == {"MonA": [5000, 1500], "MonB": [7000, 2100]}

        ld.write_display_dim_state(exported)
        assert ld.read_display_dim_state() == exported
        # Overwriting with distinct payload in existing dir verifies exist_ok=True
        updated = {"MonC": [8000, 2400]}
        ld.write_display_dim_state(updated)
        assert ld.read_display_dim_state() == updated

        # Restarted controller imports entries into recent_restores (validates malformed items strictly)
        ctrl_new = ld.ExternalDimController(recent_ttl_s=30.0)
        assert ctrl_new.import_persistent_entries("not_a_dict", 200.0) == 0
        mixed = {
            "": [7000, 2100],
            123: [7000, 2100],
            "bad_len": [7000],
            "bad_type": "7000",
            "bool_orig": [True, 0],
            "bool_dim": [7000, False],
            "float_vals": [7000.0, 2100],
            "inverted": [2100, 2100],
            "neg_dim": [7000, -1],
            "zero_dim_ok": [5000, 0],
            "K-HDMI": [7000, 2100],
        }
        assert ctrl_new.import_persistent_entries(mixed, 200.0) == 2
        assert ctrl_new.recent_restores == {
            "zero_dim_ok": (5000, 0, 230.0),
            "K-HDMI": (7000, 2100, 230.0),
        }

        # Empty write unlinks file; non-dict / corrupt JSON returns {}; OSError swallowed
        ld.write_display_dim_state({})
        assert not state_path.exists()
        state_path.write_text("[1, 2]")
        assert ld.read_display_dim_state() == {}
        state_path.write_text("{corrupt")
        assert ld.read_display_dim_state() == {}
        with monkeypatch.context() as m:
            m.setattr(ld.os, "makedirs", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ro")))
            ld.write_display_dim_state({"K-HDMI": [7000, 2100]})


class TestEdidCircuitBreakerDrmAndKscreenHealth:
    def test_evaluate_edid_fallback_all_conditions_and_guards(self):
        base = dict(
            name="DP-1",
            is_sleeping_or_idle=False,
            is_reprobing=False,
            pinned_entry=(2560, True),
            edid_len=256,
            sysfs_max_w=2560,
            wl_width=2560,
            kwin_max_w=2560,
            kwin_no_edid=False,
        )
        assert ld.evaluate_edid_fallback(**base) == {"should_reprobe": False, "reasons": []}

        # Guards: sleeping, reprobing, empty name, internal eDP-*
        for overrides in (
            {"is_sleeping_or_idle": True, "edid_len": 0},
            {"is_reprobing": True, "edid_len": 0},
            {"name": "", "edid_len": 0},
            {"name": "eDP-1", "edid_len": 0},
        ):
            assert ld.evaluate_edid_fallback(**{**base, **overrides}) == {"should_reprobe": False, "reasons": []}

        # 1. EDID lost (edid=0 when prev_had_edid=True or pinned_entry=None), ignored for analog VGA (prev_had_edid=False)
        assert ld.evaluate_edid_fallback(**{**base, "edid_len": 0, "sysfs_max_w": 1024}) == {
            "should_reprobe": True,
            "reasons": ["edid=0B, sysfs_max=1024px"],
        }
        assert ld.evaluate_edid_fallback(**{**base, "pinned_entry": None, "edid_len": 0, "sysfs_max_w": 1024}) == {
            "should_reprobe": True,
            "reasons": ["edid=0B, sysfs_max=1024px"],
        }
        assert ld.evaluate_edid_fallback(**{**base, "pinned_entry": (1024, False), "edid_len": 0, "wl_width": 1024}) == {
            "should_reprobe": False,
            "reasons": [],
        }

        # 2. KWin mode table stale (requires edid_len >= 128 and 0 < kwin_max_w < sysfs_max_w)
        assert ld.evaluate_edid_fallback(**{**base, "edid_len": 127, "kwin_max_w": 640})["should_reprobe"] is False
        assert ld.evaluate_edid_fallback(**{**base, "edid_len": 128, "kwin_max_w": 0})["should_reprobe"] is False
        assert ld.evaluate_edid_fallback(**{**base, "edid_len": 128, "kwin_max_w": 1}) == {
            "should_reprobe": True,
            "reasons": ["kwin_max=1px < sysfs_max=2560px"],
        }

        # 3. Active width dropped (requires pinned_entry present and 0 < wl_width < prev_w)
        assert ld.evaluate_edid_fallback(**{**base, "wl_width": 0})["should_reprobe"] is False
        assert ld.evaluate_edid_fallback(**{**base, "wl_width": 1}) == {
            "should_reprobe": True,
            "reasons": ["active=1px < pre_sleep=2560px"],
        }

        # 4. Phantom no-EDID KWin UUID (requires edid_len >= 128 and kwin_no_edid)
        assert ld.evaluate_edid_fallback(**{**base, "edid_len": 127, "kwin_no_edid": True})["should_reprobe"] is False
        assert ld.evaluate_edid_fallback(**{**base, "edid_len": 128, "kwin_no_edid": True}) == {
            "should_reprobe": True,
            "reasons": ["kwin_uuid_missing_edid (sysfs_edid=128B)"],
        }

    def test_evaluate_ddcci_circuit_breaker(self):
        base = dict(
            has_healthy_ext=True,
            ext_displays_present=False,
            should_check=True,
            already_attempted=False,
            last_restart_ts=0.0,
            now_mono=100.0,
            cooldown_sec=600.0,
        )
        assert ld.evaluate_ddcci_circuit_breaker(**base) == {"action": "restart", "remaining_sec": 0}
        assert ld.evaluate_ddcci_circuit_breaker(**{**base, "has_healthy_ext": False}) == {"action": "skip", "remaining_sec": 0}
        assert ld.evaluate_ddcci_circuit_breaker(**{**base, "ext_displays_present": True}) == {"action": "skip", "remaining_sec": 0}
        assert ld.evaluate_ddcci_circuit_breaker(**{**base, "should_check": False}) == {"action": "skip", "remaining_sec": 0}

        # Already attempted -> open_exhausted with remaining cooldown (clamped >= 0)
        assert ld.evaluate_ddcci_circuit_breaker(
            **{**base, "already_attempted": True, "last_restart_ts": 100.0, "now_mono": 110.0}
        ) == {"action": "open_exhausted", "remaining_sec": 590}
        assert ld.evaluate_ddcci_circuit_breaker(
            **{**base, "already_attempted": True, "last_restart_ts": 100.0, "now_mono": 900.0}
        ) == {"action": "open_exhausted", "remaining_sec": 0}

        # Within cooldown (even sub-second remaining -> int(0.5)==0) -> open_cooldown
        assert ld.evaluate_ddcci_circuit_breaker(
            **{**base, "last_restart_ts": 100.0, "now_mono": 699.5}
        ) == {"action": "open_cooldown", "remaining_sec": 0}
        assert ld.evaluate_ddcci_circuit_breaker(
            **{**base, "last_restart_ts": 100.0, "now_mono": 699.0}
        ) == {"action": "open_cooldown", "remaining_sec": 1}
        # Exact cooldown elapsed (600.0s) -> restart allowed again
        assert ld.evaluate_ddcci_circuit_breaker(
            **{**base, "last_restart_ts": 100.0, "now_mono": 700.0}
        ) == {"action": "restart", "remaining_sec": 0}
        # Small positive last_restart_ts=0.5 still counts as a real timestamp
        assert ld.evaluate_ddcci_circuit_breaker(
            **{**base, "last_restart_ts": 0.5, "now_mono": 100.5}
        ) == {"action": "open_cooldown", "remaining_sec": 500}

    def test_evaluate_drm_disconnect_policy(self):
        base = dict(
            force=False,
            is_reprobing=False,
            has_authoritative_dpms=True,
            is_sleeping_or_idle=False,
            sysfs_display_sleeping=True,
            in_s3_resume_window=False,
            session_locked=False,
            in_wake_settle_window=False,
        )
        # Authoritative DPMS overrides stale sysfs_display_sleeping=True -> schedule 2.5s
        assert ld.evaluate_drm_disconnect_policy(**base) == {
            "action": "schedule_rebind",
            "enforce_dpms_off": False,
            "delay_sec": 2.5,
        }
        assert ld.evaluate_drm_disconnect_policy(**{**base, "in_wake_settle_window": True}) == {
            "action": "schedule_rebind",
            "enforce_dpms_off": False,
            "delay_sec": 4.5,
        }
        # Without authoritative DPMS, sysfs_display_sleeping=True defers without enforce_dpms_off
        assert ld.evaluate_drm_disconnect_policy(**{**base, "has_authoritative_dpms": False}) == {
            "action": "defer_asleep",
            "enforce_dpms_off": False,
            "delay_sec": 0.0,
        }
        # Reprobing defers when force=False, proceeds when force=True
        assert ld.evaluate_drm_disconnect_policy(**{**base, "is_reprobing": True}) == {
            "action": "defer_reprobing",
            "enforce_dpms_off": False,
            "delay_sec": 0.0,
        }
        assert ld.evaluate_drm_disconnect_policy(**{**base, "force": True, "is_reprobing": True}) == {
            "action": "schedule_rebind",
            "enforce_dpms_off": False,
            "delay_sec": 2.5,
        }
        # Asleep / S3 resume / locked defer; only is_sleeping_or_idle sets enforce_dpms_off=True
        assert ld.evaluate_drm_disconnect_policy(**{**base, "is_sleeping_or_idle": True}) == {
            "action": "defer_asleep",
            "enforce_dpms_off": True,
            "delay_sec": 0.0,
        }
        assert ld.evaluate_drm_disconnect_policy(**{**base, "in_s3_resume_window": True}) == {
            "action": "defer_asleep",
            "enforce_dpms_off": False,
            "delay_sec": 0.0,
        }
        assert ld.evaluate_drm_disconnect_policy(**{**base, "session_locked": True}) == {
            "action": "defer_asleep",
            "enforce_dpms_off": False,
            "delay_sec": 0.0,
        }

    def test_parse_kscreen_output_health(self):
        assert ld.parse_kscreen_output_health("", None) == (set(), {})

        txt = """
\tBrightness control: supported, set to 70% and dimming to 30%
\tenabled
\tBrightness control: supported, set to 70% and dimming to 25%
\x1b[01;32mOutput: \x1b[0m1 DP-1 b16a3271-efaa-470e-b978-e6acd74fe822
\tBrightness control: supported, set to 70% and dimming to 15%
\tenabled
\tBrightness control: supported, set to 70% and dimming to 30%
Output: 2 DP-2 e6970e43-a850-4d92-8381-0d125c1b1fa1
\tenabled
\tdisabled
\tBrightness control: supported, set to 70% and dimming to 30%
Output: 3 eDP-1 b09789b6-db8c-47c5-8ac5-20ca7e7f88db
\tenabled
\tBrightness control: supported, set to 30% and dimming to 100%
Output: 4 HDMI-A-1 4ddc8bb3-0a4d-4473-9e44-9a6b867c5f1e
\tenabled
\tBrightness control: supported, set to 70% and dimming to 0%
Output: 5 DP-3 11111111-2222-3333-4444-555555555555
\tenabled
\tBrightness control: supported, set to 70% and dimming to 1%
Output: 6 DP-4 66666666-7777-8888-9999-000000000000
\tBrightness control: supported, set to 70% and dimming to 40%
"""
        kwin_cfg = [
            "ignored_non_dict",
            {"name": "setups", "data": []},
            {"name": "outputs", "data": "not_a_list"},
            {
                "name": "outputs",
                "data": [
                    "bad_item",
                    {"uuid": "", "edidHash": None},
                    {"uuid": ["unhashable_list"]},
                    {"uuid": "b09789b6-db8c-47c5-8ac5-20ca7e7f88db"},  # eDP-1 without edidHash must NOT be flagged
                    {"uuid": "b16a3271-efaa-470e-b978-e6acd74fe822"},  # phantom no-EDID -> flagged
                    {"uuid": "e6970e43-a850-4d92-8381-0d125c1b1fa1", "edidHash": "abc123"},  # valid hash -> ok
                    {"uuid": "4ddc8bb3-0a4d-4473-9e44-9a6b867c5f1e", "edidIdentifier": "DEL123"},  # valid id -> ok
                ],
            },
        ]
        no_edid, stuck = ld.parse_kscreen_output_health(txt, kwin_cfg)
        assert no_edid == {"DP-1"}
        assert stuck == {"DP-1": 30, "DP-3": 1}

        # Invalid kwin_cfg_data still returns stuck_dimmed without crashing
        assert ld.parse_kscreen_output_health(txt, {"not": "list"}) == (set(), {"DP-1": 30, "DP-3": 1})
