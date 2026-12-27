import errno
import json
import os
import pytest

import bin.legion_power as lp


class TestParseJsoncAndLoadConfig:
    def test_parse_jsonc_strips_comments_and_trailing_commas_preserving_strings(self):
        # Comment-only input (no string group match at all) must strip cleanly to {}
        assert lp.parse_jsonc("// header comment\n/* block\ncomment */\n{}") == {}

        raw = """
        {
          // single-line comment with "quotes"
          "url": "https://courses.ut.edu.vn // not a comment /* also not */",
          "escaped": "quote \\" // still string /* inside */ end",
          /* multi-line
             comment */
          "list": [1, 2, 3, ],
          "nested": { "a": 10, },
        }
        """
        parsed = lp.parse_jsonc(raw)
        assert parsed == {
            "url": "https://courses.ut.edu.vn // not a comment /* also not */",
            "escaped": 'quote " // still string /* inside */ end',
            "list": [1, 2, 3],
            "nested": {"a": 10},
        }

    @pytest.mark.parametrize("bad_root", ["[]", "[1, 2]", "123", '"hello"', "true", "null"])
    def test_parse_jsonc_rejects_non_object_root(self, bad_root):
        with pytest.raises(ValueError) as exc_info:
            lp.parse_jsonc(bad_root)
        assert str(exc_info.value) == "Configuration root must be a JSON object"

    def test_parse_jsonc_invalid_syntax_raises(self):
        with pytest.raises(json.JSONDecodeError):
            lp.parse_jsonc("{ invalid json ")

    def test_load_config_prefers_jsonc_over_json(self, tmp_path, monkeypatch):
        jsonc_p = tmp_path / "config.jsonc"
        json_p = tmp_path / "config.json"
        jsonc_p.write_text('{ // comment\n "mode": "jsonc", }', encoding="utf-8")
        json_p.write_text('{"mode": "json"}', encoding="utf-8")
        monkeypatch.setattr(lp, "CONFIG_JSONC_PATH", str(jsonc_p))
        monkeypatch.setattr(lp, "CONFIG_JSON_PATH", str(json_p))

        cfg, err = lp.load_config()
        assert cfg == {"mode": "jsonc"}
        assert err is None

    def test_load_config_falls_back_to_json_when_jsonc_missing(self, tmp_path, monkeypatch):
        jsonc_p = tmp_path / "config.jsonc"
        json_p = tmp_path / "config.json"
        json_p.write_text('{"mode": "json_only"}', encoding="utf-8")
        monkeypatch.setattr(lp, "CONFIG_JSONC_PATH", str(jsonc_p))
        monkeypatch.setattr(lp, "CONFIG_JSON_PATH", str(json_p))

        cfg, err = lp.load_config()
        assert cfg == {"mode": "json_only"}
        assert err is None

    def test_load_config_returns_empty_when_no_files_exist(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "CONFIG_JSONC_PATH", str(tmp_path / "missing.jsonc"))
        monkeypatch.setattr(lp, "CONFIG_JSON_PATH", str(tmp_path / "missing.json"))
        cfg, err = lp.load_config()
        assert cfg == {}
        assert err is None

    def test_load_config_reports_broken_jsonc_without_silent_fallback(self, tmp_path, monkeypatch):
        jsonc_p = tmp_path / "config.jsonc"
        json_p = tmp_path / "config.json"
        jsonc_p.write_text("[]", encoding="utf-8")
        json_p.write_text('{"mode": "fallback"}', encoding="utf-8")
        monkeypatch.setattr(lp, "CONFIG_JSONC_PATH", str(jsonc_p))
        monkeypatch.setattr(lp, "CONFIG_JSON_PATH", str(json_p))

        cfg, err = lp.load_config()
        assert cfg == {}
        assert err == "config.jsonc error: Configuration root must be a JSON object"


class TestClampWattsAndSubdict:
    def test_clamp_watts_numeric_and_bounds(self):
        assert lp._clamp_watts(65, (15, 165), 30) == 65
        assert lp._clamp_watts(15, (15, 165), 30) == 15
        assert lp._clamp_watts(165, (15, 165), 30) == 165
        assert lp._clamp_watts(10, (15, 165), 30) == 15
        assert lp._clamp_watts(200, (15, 165), 30) == 165
        assert lp._clamp_watts(44.6, (15, 165), 30) == 45
        assert lp._clamp_watts("75", (15, 165), 30) == 75

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, None, "abc", {}, [], float("nan"), float("inf"), float("-inf"), "nan", "inf"],
    )
    def test_clamp_watts_rejects_booleans_non_finite_and_invalid_types(self, bad_val):
        assert lp._clamp_watts(bad_val, (15, 165), 65) == 65
        assert lp._clamp_watts(bad_val, (80, 175), 50) == 80

    def test_subdict_extracts_valid_dicts_only(self):
        assert lp._subdict({"a": {"x": 1}}, "a") == {"x": 1}
        assert lp._subdict({"a": "not_dict"}, "a") == {}
        assert lp._subdict({"a": None}, "a") == {}
        assert lp._subdict({}, "a") == {}
        assert lp._subdict(None, "a") == {}
        assert lp._subdict(["a"], "a") == {}


class TestBatteryConservation:
    def test_parse_charge_type_variants(self):
        assert lp.parse_charge_type("Fast Standard [Long_Life]") == (
            "Long_Life",
            ["Fast", "Standard", "Long_Life"],
        )
        assert lp.parse_charge_type("[Standard] Long_Life Fast") == (
            "Standard",
            ["Standard", "Long_Life", "Fast"],
        )
        # Single-character mode inside brackets has len == 3 (> 2) and IS valid
        assert lp.parse_charge_type("[A] B") == ("A", ["A", "B"])
        assert lp.parse_charge_type("Fast Standard Long_Life") == (
            None,
            ["Fast", "Standard", "Long_Life"],
        )
        # Empty brackets "[]" have len == 2 and must NOT be treated as a valid active mode
        assert lp.parse_charge_type("[] Standard") == (None, ["[]", "Standard"])
        assert lp.parse_charge_type("[Standard Long_Life]") == (None, ["[Standard", "Long_Life]"])
        assert lp.parse_charge_type("") == (None, [])

    def test_resolve_and_get_conservation_mode(self, tmp_path, monkeypatch):
        ct_p = tmp_path / "charge_types"
        leg_p = tmp_path / "conservation_mode"
        vpc_dir1 = tmp_path / "VPC2004:01"
        vpc_dir0 = tmp_path / "VPC2004:00"
        monkeypatch.setattr(lp, "BATTERY_CHARGE_TYPES_NODE", str(ct_p))
        monkeypatch.setattr(lp, "CONSERVATION_MODE_NODE", str(leg_p))
        monkeypatch.setattr(lp, "LEGACY_CONSERVATION_GLOB", str(tmp_path / "VPC2004:*" / "conservation_mode"))

        # Prefers charge_types over legacy
        ct_p.write_text("Fast [Standard] Long_Life\n")
        leg_p.write_text("1\n")
        assert lp._resolve_conservation_node() == (str(ct_p), "charge_types")
        assert lp.get_conservation_mode() == (False, str(ct_p))

        ct_p.write_text("Fast Standard [Long_Life]\n")
        leg_p.write_text("0\n")
        assert lp.get_conservation_mode() == (True, str(ct_p))

        # Unreadable charge_types returns (False, ct_p) without falling back to legacy
        def raise_oserror(*_a, **_kw):
            raise OSError(errno.EACCES, "denied")

        with monkeypatch.context() as m:
            m.setattr("builtins.open", raise_oserror)
            assert lp.get_conservation_mode() == (False, str(ct_p))

        # Legacy used when charge_types does not exist
        ct_p.unlink()
        leg_p.write_text("1\n")
        assert lp._resolve_conservation_node() == (str(leg_p), "legacy")
        assert lp.get_conservation_mode() == (True, str(leg_p))
        leg_p.write_text("0\n")
        assert lp.get_conservation_mode() == (False, str(leg_p))

        # Sorted flat VPC2004:* glob fallback when default legacy node is absent
        leg_p.unlink()
        vpc_dir1.mkdir()
        vpc_dir0.mkdir()
        alt1 = vpc_dir1 / "conservation_mode"
        alt0 = vpc_dir0 / "conservation_mode"
        alt1.write_text("0\n")
        alt0.write_text("1\n")
        assert lp._resolve_conservation_node() == (str(alt0), "legacy")
        assert lp.get_conservation_mode() == (True, str(alt0))

        alt0.unlink()
        alt1.unlink()
        assert lp._resolve_conservation_node() == (str(leg_p), "legacy")
        assert lp.get_conservation_mode() == (False, str(leg_p))

    def test_set_conservation_mode_charge_types_and_legacy(self, tmp_path, monkeypatch):
        ct_p = tmp_path / "charge_types"
        leg_p = tmp_path / "conservation_mode"
        monkeypatch.setattr(lp, "BATTERY_CHARGE_TYPES_NODE", str(ct_p))
        monkeypatch.setattr(lp, "CONSERVATION_MODE_NODE", str(leg_p))
        monkeypatch.setattr(lp, "LEGACY_CONSERVATION_GLOB", str(tmp_path / "VPC2004:*" / "conservation_mode"))

        # Missing node
        ok, msg = lp.set_conservation_mode(True)
        assert (ok, msg) == (False, f"Battery charge node not found: {leg_p}")

        # Not writable (verifies os.W_OK flag specifically)
        ct_p.write_text("Fast [Standard] Long_Life\n")
        seen_modes = []
        with monkeypatch.context() as m:
            m.setattr(lp.os, "access", lambda p, mode: seen_modes.append(mode) and False)
            ok, msg = lp.set_conservation_mode(True)
            assert (ok, msg) == (False, f"Node not writable: {ct_p}")
            assert seen_modes == [os.W_OK]

        # Unsupported choice
        ct_p.write_text("Fast [Standard]\n")
        ok, msg = lp.set_conservation_mode(True)
        assert (ok, msg) == (False, "Unsupported charge_type 'Long_Life' (choices: Fast Standard)")

        # Successful charge_types enable & disable with simulated kernel bracketing
        real_open = open
        written = []

        class KernelChargeTypesFile:
            def __init__(self, path, mode="r", *args, **kwargs):
                self.path = path
                self.mode = mode
                self.buf = ""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                if "w" in self.mode:
                    written.append(self.buf)
                    other = "Standard" if self.buf == "Long_Life" else "Long_Life"
                    with real_open(self.path, "w") as wf:
                        wf.write(f"Fast [{self.buf}] {other}\n")

            def read(self):
                with real_open(self.path) as rf:
                    return rf.read()

            def write(self, data):
                self.buf += data

        ct_p.write_text("Fast [Standard] Long_Life\n")
        with monkeypatch.context() as m:
            m.setattr("builtins.open", KernelChargeTypesFile)
            assert lp.set_conservation_mode(True) == (True, "Conservation 80% ON")
            assert lp.set_conservation_mode(False) == (True, "Full Charge 100% ON")
            assert written == ["Long_Life", "Standard"]

        # Read-back mismatch on charge_types
        ct_p.write_text("Fast [Standard] Long_Life\n")
        assert lp.set_conservation_mode(True) == (False, "Read-back mismatch: expected Long_Life, got None")

        # OSError with strerror vs raw OSError without strerror
        def fail_on_write_errno(path, mode="r", *args, **kwargs):
            if "w" in mode:
                raise OSError(errno.EIO, "I/O error")
            return real_open(path, mode, *args, **kwargs)

        def fail_on_write_plain(path, mode="r", *args, **kwargs):
            if "w" in mode:
                raise OSError("plain write failure")
            return real_open(path, mode, *args, **kwargs)

        ct_p.write_text("Fast [Standard] Long_Life\n")
        with monkeypatch.context() as m:
            m.setattr("builtins.open", fail_on_write_errno)
            assert lp.set_conservation_mode(True) == (False, "Write failed: I/O error")
        with monkeypatch.context() as m:
            m.setattr("builtins.open", fail_on_write_plain)
            assert lp.set_conservation_mode(True) == (False, "Write failed: plain write failure")

        # Legacy node write + read-back verification + mismatch
        ct_p.unlink()
        leg_p.write_text("0\n")
        assert lp.set_conservation_mode(True) == (True, "Conservation 80% ON")
        assert leg_p.read_text().strip() == "1"
        assert lp.set_conservation_mode(False) == (True, "Full Charge 100% ON")
        assert leg_p.read_text().strip() == "0"

        class StaleLegacyFile(KernelChargeTypesFile):
            def __exit__(self, *args):
                if "w" in self.mode:
                    with real_open(self.path, "w") as wf:
                        wf.write("0\n")

        with monkeypatch.context() as m:
            m.setattr("builtins.open", StaleLegacyFile)
            assert lp.set_conservation_mode(True) == (False, "Read-back mismatch: expected 1, got 0")


class TestPlatformProfile:
    def test_get_platform_profile_and_read_current_profile_id(self, tmp_path, monkeypatch):
        node = tmp_path / "platform_profile"
        monkeypatch.setattr(lp, "PLATFORM_PROFILE_NODE", str(node))

        # _read_current_profile_id: missing file -> "", explicit arg -> arg
        assert lp._read_current_profile_id(None) == ""
        assert lp._read_current_profile_id("") == ""
        assert lp._read_current_profile_id("balanced") == "balanced"

        # Missing file -> exact unknown fallback dict
        assert lp.get_platform_profile() == {
            "id": "unknown",
            "alias": "unknown",
            "title": "Unknown Mode",
            "led": "Unknown",
            "led_color_code": "\033[0m",
            "msg": "unknown",
            "icon_file": "balanced.svg",
            "fallback_icon": "battery-profile-balanced",
            "desc": "unknown",
        }

        # Empty file -> remains unknown for get_platform_profile, "" for _read_current_profile_id
        node.write_text("   \n")
        assert lp.get_platform_profile()["id"] == "unknown"
        assert lp._read_current_profile_id(None) == ""

        # Known profiles
        for prof_id, alias in (
            ("low-power", "quiet"),
            ("balanced", "balanced"),
            ("performance", "perf"),
            ("max-power", "extreme"),
            ("custom", "custom"),
        ):
            node.write_text(f" {prof_id}\n")
            info = lp.get_platform_profile()
            assert info is lp.PLATFORM_PROFILES[prof_id]
            assert info["id"] == prof_id
            assert info["alias"] == alias
            assert lp._read_current_profile_id(None) == prof_id

        # Unrecognized vendor profile checks every fallback field
        node.write_text("cool-boost\n")
        assert lp.get_platform_profile() == {
            "id": "cool-boost",
            "alias": "cool-boost",
            "title": "Cool-boost Mode",
            "led": "Unknown",
            "led_color_code": "\033[0m",
            "msg": "cool-boost",
            "icon_file": "balanced.svg",
            "fallback_icon": "battery-profile-balanced",
            "desc": "cool-boost",
        }

        # Read OSError -> unknown / ""
        with monkeypatch.context() as m:
            m.setattr("builtins.open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("err")))
            assert lp.get_platform_profile()["id"] == "unknown"
            assert lp._read_current_profile_id(None) == ""
