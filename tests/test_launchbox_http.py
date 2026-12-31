#!/usr/bin/env python3
"""Real HTTP regression for review-bound LaunchBox migration."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))


class LaunchBoxHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["OPENBOX_DATA_DIR"] = cls.tmp.name
        import openbox
        import web_app

        cls.openbox = openbox
        web_app.TOKEN = "launchbox-http-token"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), web_app.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.tmp.cleanup()
        os.environ.pop("OPENBOX_DATA_DIR", None)

    def setUp(self):
        self.openbox.STATE_STORE.save({"games": [], "profiles": {}, "settings": {}})
        self.xml = Path(self.tmp.name) / "platform.xml"
        self.xml.write_text("<LaunchBox><Game><ID>lb-1</ID><DatabaseID>9001</DatabaseID><Title>Quake</Title><Platform>PC</Platform></Game></LaunchBox>", encoding="utf-8")

    def post(self, path, body, token="launchbox-http-token"):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-OpenBox-Token": token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_preview_apply_token_and_auth(self):
        payload = {"xml_path": str(self.xml), "options": {"path_mappings": {}}}
        status, preview = self.post("/api/v2/import/launchbox/preview", payload)
        self.assertEqual(status, 200)
        self.assertEqual(preview["added"], 1)
        status, result = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(self.xml), "plan": preview["plan"], "preview_token": preview["preview_token"],
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["added"], 1)
        self.assertEqual(self.openbox.load_state()["games"][0]["launchbox_source_id"], "lb-1")
        status, body = self.post("/api/v2/import/launchbox/preview", payload, token="wrong")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "Unauthorized")

    def test_import_sources_expand_tilde_paths(self):
        from api_errors import BadRequest
        from handlers import imports as imports_handlers

        home = Path(self.tmp.name) / "home"
        launchbox = home / "LaunchBox" / "Metadata.xml"
        launchbox.parent.mkdir(parents=True, exist_ok=True)
        launchbox.write_text(self.xml.read_text(encoding="utf-8"), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            # "~/LaunchBox/Metadata.xml" used to be reported as missing because
            # the tilde was never expanded.
            self.assertEqual(
                Path(imports_handlers._existing_source_path("~/LaunchBox/Metadata.xml", "LaunchBox XML")).resolve(),
                launchbox.resolve(),
            )
            with self.assertRaises(BadRequest):
                imports_handlers._existing_source_path("~/LaunchBox/missing.xml", "LaunchBox XML")

        # Both preview routes must go through the expanding helper.
        calls = []
        real = imports_handlers._existing_source_path

        def recording(raw, label):
            calls.append(label)
            return real(raw, label)

        with mock.patch.object(imports_handlers, "_existing_source_path", side_effect=recording):
            status, _ = self.post("/api/v2/import/launchbox/preview", {"xml_path": str(self.xml), "options": {}})
            self.assertEqual(status, 200)
        self.assertEqual(calls, ["LaunchBox XML"])

    def test_apply_ignores_tampered_client_operations(self):
        status, preview = self.post("/api/v2/import/launchbox/preview", {
            "xml_path": str(self.xml), "options": {},
        })
        self.assertEqual(status, 200)
        preview["plan"]["operations"][0]["game"]["name"] = "Forged"
        status, result = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(self.xml), "plan": preview["plan"],
            "preview_token": preview["preview_token"], "options": {},
        })
        self.assertEqual(status, 200)
        self.assertEqual(self.openbox.load_state()["games"][0]["name"], "Quake")

    def test_apply_without_plan_uses_same_transactional_planner(self):
        status, result = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(self.xml), "options": {},
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["added"], 1)
        self.assertEqual(self.openbox.load_state()["games"][0]["name"], "Quake")

    def test_esde_preview_apply_and_source_stale(self):
        esde = Path(self.tmp.name) / "gamelist.xml"
        esde.write_text(
            "<gameList><game><path>./quake.zip</path><name>Quake</name>"
            "<system>pc</system><id>esde-q1</id></game></gameList>",
            encoding="utf-8",
        )
        status, preview = self.post("/api/v2/import/esde/preview", {"xml_path": str(esde)})
        self.assertEqual(status, 200)
        self.assertEqual(preview["counts"]["added"], 1)
        status, result = self.post("/api/v2/import/esde/apply", {
            "xml_path": str(esde), "plan": preview, "preview_token": preview["preview_token"],
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["added"], 1)
        self.assertEqual(self.openbox.load_state()["games"][0]["source_identity"], "esde:esde-q1")

        esde.write_text(
            "<gameList><game><path>./quake.zip</path><name>Quake changed</name>"
            "<system>pc</system><id>esde-q1</id></game></gameList>",
            encoding="utf-8",
        )
        status, body = self.post("/api/v2/import/esde/apply", {
            "xml_path": str(esde), "plan": preview, "preview_token": preview["preview_token"],
        })
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "ESDE_STALE_PLAN")

    def test_esde_apply_without_plan_and_invalid_source(self):
        esde = Path(self.tmp.name) / "gamelist.xml"
        esde.write_text(
            "<gameList><game><path>./doom.zip</path><name>Doom</name></game></gameList>",
            encoding="utf-8",
        )
        status, result = self.post("/api/v2/import/esde/apply", {"xml_path": str(esde)})
        self.assertEqual(status, 200)
        self.assertEqual(result["added"], 1)

        esde.write_text("<not-a-gamelist/>", encoding="utf-8")
        status, body = self.post("/api/v2/import/esde/preview", {"xml_path": str(esde)})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "ESDE_INVALID_SOURCE")
        status, body = self.post("/api/v2/import/esde/apply", {"xml_path": str(esde)})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "ESDE_INVALID_SOURCE")

        status, body = self.post("/api/v2/import/esde/preview", {
            "xml_path": str(Path(self.tmp.name) / "missing-gamelist.xml"),
        })
        self.assertEqual(status, 400)

    def test_launchbox_compact_apply_over_64kib_and_stale_or_malformed_rejections(self):
        # Generate 260 games so full preview plan exceeds the 65,536-byte HTTP body cap.
        rows = [
            f"<Game><ID>lb-{i}</ID><Title>Large Title {i:04d}</Title>"
            f"<ApplicationPath>C:\\Games\\SNES\\Rom_{i:04d}.sfc</ApplicationPath>"
            f"<Platform>SNES</Platform><EmulatorId>lb-snes</EmulatorId>"
            f"<CommandLine>rm -rf /tmp/evil-{i}</CommandLine></Game>"
            for i in range(260)
        ]
        # Add 1 duplicate source row and 1 malformed row (missing ID) to verify separation & no double count.
        rows.append("<Game><ID>lb-0</ID><Title>Large Title 0000 Duplicate</Title></Game>")
        rows.append("<Game><ID></ID><Title>Malformed Missing ID</Title></Game>")
        large_xml = Path(self.tmp.name) / "large_lb.xml"
        large_xml.write_text("<LaunchBox>" + "".join(rows) + "</LaunchBox>", encoding="utf-8")

        opts = {
            "path_mappings": [{"source": "C:\\Games", "destination": "/roms"}],
            "emulator_profile_map": {"lb-snes": "retroarch-snes"},
        }
        status, preview = self.post("/api/v2/import/launchbox/preview", {
            "xml_path": str(large_xml), "options": opts,
        })
        self.assertEqual(status, 200)
        self.assertEqual(preview["added"], 260)
        self.assertEqual(preview["duplicates"], 1)
        self.assertEqual(preview["skipped"], 1)
        self.assertEqual(preview["skipped_malformed"], 1)
        self.assertIn("CommandLine", preview["unsupported_fields"])

        # Full plan exceeds the 65,536-byte body cap -> rejected (400 Request is too large)!
        full_payload = {
            "xml_path": str(large_xml),
            "plan": preview["plan"],
            "preview_token": preview["preview_token"],
            "options": opts,
        }
        self.assertGreater(len(json.dumps(full_payload).encode()), 65_536)
        status_oversized, body_oversized = self.post("/api/v2/import/launchbox/apply", full_payload)
        self.assertEqual(status_oversized, 400)
        self.assertIn("too large", str(body_oversized.get("error", "")).lower())

        # Malformed compact requests MUST return 400 and NEVER fall through to unreviewed apply!
        for bad in (
            {"xml_path": str(large_xml), "preview_token": preview["preview_token"]},
            {"xml_path": str(large_xml), "source_digest": preview["source_digest"]},
            {"xml_path": str(large_xml), "preview_token": "", "source_digest": preview["source_digest"]},
            {"xml_path": str(large_xml), "preview_token": preview["preview_token"], "source_digest": ""},
            {"xml_path": str(large_xml), "plan": None},
            {"xml_path": str(large_xml), "plan": {}},
            {"xml_path": str(large_xml), "preview_token": preview["preview_token"], "source_digest": preview["source_digest"], "options": "bad"},
        ):
            bad_status, _ = self.post("/api/v2/import/launchbox/apply", bad)
            self.assertEqual(bad_status, 400, f"expected 400 for {bad!r}")
            self.assertEqual(len(self.openbox.load_state()["games"]), 0)

        # Stale options -> 409 Conflict
        st_opts, body_opts = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(large_xml),
            "options": {"overwrite_fields": True},
            "preview_token": preview["preview_token"],
            "source_digest": preview["source_digest"],
            "state_revision": preview["state_revision"],
        })
        self.assertEqual(st_opts, 409)
        self.assertEqual(body_opts["code"], "LAUNCHBOX_STALE_PLAN")
        self.assertEqual(len(self.openbox.load_state()["games"]), 0)

        # Stale exclusions (added via /api/v2/import/exclusions while games stay empty!) -> 409 Conflict
        ex_st, _ = self.post("/api/v2/import/exclusions", {"source": "launchbox", "external_id": "lb-0"})
        self.assertEqual(ex_st, 200)
        st_excl, body_excl = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(large_xml),
            "options": opts,
            "preview_token": preview["preview_token"],
            "source_digest": preview["source_digest"],
            "state_revision": preview["state_revision"],
        })
        self.assertEqual(st_excl, 409)
        self.assertEqual(body_excl["code"], "LAUNCHBOX_STALE_PLAN")
        self.assertEqual(len(self.openbox.load_state()["games"]), 0)

        # Fresh preview reflects exclusion; compact apply body is tiny (< 1 KiB) and succeeds!
        st2, preview2 = self.post("/api/v2/import/launchbox/preview", {
            "xml_path": str(large_xml), "options": opts,
        })
        self.assertEqual(st2, 200)
        self.assertEqual(preview2["added"], 259)
        self.assertEqual(preview2["excluded"], 2)  # both lb-0 entries excluded

        # Stale XML file on disk -> 409 Conflict
        orig_xml_text = large_xml.read_text(encoding="utf-8")
        large_xml.write_text(orig_xml_text + " ", encoding="utf-8")
        compact_req = {
            "xml_path": str(large_xml),
            "options": opts,
            "preview_token": preview2["preview_token"],
            "source_digest": preview2["source_digest"],
            "state_revision": preview2["state_revision"],
        }
        self.assertLess(len(json.dumps(compact_req).encode()), 1024)
        st_file, body_file = self.post("/api/v2/import/launchbox/apply", compact_req)
        self.assertEqual(st_file, 409)
        self.assertEqual(body_file["code"], "LAUNCHBOX_STALE_PLAN")
        self.assertEqual(len(self.openbox.load_state()["games"]), 0)

        # Restore file -> compact apply succeeds!
        large_xml.write_text(orig_xml_text, encoding="utf-8")
        st_ok, res_ok = self.post("/api/v2/import/launchbox/apply", compact_req)
        self.assertEqual(st_ok, 200)
        self.assertEqual(res_ok["added"], 259)
        self.assertEqual(res_ok["excluded"], 2)
        saved = self.openbox.load_state()["games"]
        self.assertEqual(len(saved), 259)
        self.assertEqual(saved[0]["path"], "/roms/SNES/Rom_0001.sfc")
        self.assertEqual(saved[0]["emulator_adapter_id"], "retroarch-snes")
        self.assertTrue(all("launch" not in g for g in saved))

        # Replaying compact apply after library changed -> 409 Conflict (stale library)
        st_lib, body_lib = self.post("/api/v2/import/launchbox/apply", compact_req)
        self.assertEqual(st_lib, 409)
        self.assertEqual(body_lib["code"], "LAUNCHBOX_STALE_PLAN")

        # Unchanged reimport preserves user fields and produces 0 adds, 259 merges with empty changes
        st_re, prev_re = self.post("/api/v2/import/launchbox/preview", {
            "xml_path": str(large_xml), "options": opts,
        })
        self.assertEqual(st_re, 200)
        self.assertEqual(prev_re["added"], 0)
        self.assertEqual(prev_re["merged"], 259)
        self.assertTrue(all(
            op["changes"] == {} for op in prev_re["plan"]["operations"] if op["action"] == "merge"
        ))

    def test_esde_compact_apply_over_64kib_and_stale_or_malformed_rejections(self):
        rows = [
            f"<game><id>e-{i}</id><path>/roms/esde_{i:04d}.zip</path>"
            f"<name>ESDE Title {i:04d}</name><command>bad-cmd-{i}</command></game>"
            for i in range(260)
        ]
        rows.append("<game><id>e-1</id><path>/roms/esde_0001.zip</path><name>ESDE Dup</name></game>")
        rows.append("<game><path>/roms/missing_name.zip</path></game>")
        esde_xml = Path(self.tmp.name) / "large_esde.xml"
        esde_xml.write_text("<gameList>" + "".join(rows) + "</gameList>", encoding="utf-8")

        st, preview = self.post("/api/v2/import/esde/preview", {"xml_path": str(esde_xml)})
        self.assertEqual(st, 200)
        self.assertEqual(preview["counts"]["added"], 260)
        self.assertEqual(preview["counts"]["duplicates"], 1)
        self.assertEqual(preview["counts"]["skipped"], 1)
        self.assertEqual(preview["counts"]["skipped_malformed"], 1)

        # Full plan exceeds 64 KiB -> rejected (400 Request is too large)!
        full_body = {"xml_path": str(esde_xml), "plan": preview, "preview_token": preview["preview_token"]}
        self.assertGreater(len(json.dumps(full_body).encode()), 65_536)
        st_oversized, body_oversized = self.post("/api/v2/import/esde/apply", full_body)
        self.assertEqual(st_oversized, 400)
        self.assertIn("too large", str(body_oversized.get("error", "")).lower())

        # Malformed compact request -> 400 (never falls through!)
        st_bad, _ = self.post("/api/v2/import/esde/apply", {
            "xml_path": str(esde_xml), "preview_token": preview["preview_token"],
        })
        self.assertEqual(st_bad, 400)
        self.assertEqual(len(self.openbox.load_state()["games"]), 0)

        # Stale exclusions -> 409 ESDE_STALE_PLAN
        self.post("/api/v2/import/exclusions", {"source": "esde", "external_id": "e-0"})
        st_ex, body_ex = self.post("/api/v2/import/esde/apply", {
            "xml_path": str(esde_xml),
            "options": {},
            "preview_token": preview["preview_token"],
            "source_digest": preview["source_digest"],
            "state_revision": preview["state_revision"],
        })
        self.assertEqual(st_ex, 409)
        self.assertEqual(body_ex["code"], "ESDE_STALE_PLAN")
        self.assertEqual(len(self.openbox.load_state()["games"]), 0)

        # Re-preview & apply via compact request (< 1 KiB)
        st2, preview2 = self.post("/api/v2/import/esde/preview", {"xml_path": str(esde_xml)})
        self.assertEqual(st2, 200)
        self.assertEqual(preview2["counts"]["added"], 259)
        self.assertEqual(preview2["counts"]["excluded"], 1)
        compact = {
            "xml_path": str(esde_xml),
            "options": {},
            "preview_token": preview2["preview_token"],
            "source_digest": preview2["source_digest"],
            "state_revision": preview2["state_revision"],
        }
        self.assertLess(len(json.dumps(compact).encode()), 1024)
        st_ok, res_ok = self.post("/api/v2/import/esde/apply", compact)
        self.assertEqual(st_ok, 200)
        self.assertEqual(res_ok["added"], 259)
        self.assertEqual(res_ok["excluded"], 1)
        self.assertEqual(res_ok["skipped"], 1)
        games = self.openbox.load_state()["games"]
        self.assertEqual(len(games), 259)
        self.assertTrue(all("launch" not in g and "command" not in g for g in games))

    def test_launchbox_and_esde_legacy_and_full_plan_error_paths(self):
        # LaunchBox full-plan stale checks, malformed options, invalid XML, and legacy apply
        root = Path(self.tmp.name)
        lb_xml = root / "legacy_lb.xml"
        lb_xml.write_text(
            "<LaunchBox><Game><ID>lb-legacy-1</ID><Title>Chrono Trigger</Title>"
            "<Platform>Super Nintendo Entertainment System</Platform>"
            "<ApplicationPath>/roms/ct.sfc</ApplicationPath></Game></LaunchBox>",
            encoding="utf-8",
        )
        st, report = self.post("/api/v2/import/launchbox/preview", {"xml_path": str(lb_xml)})
        self.assertEqual(st, 200)
        # Non-object plan.options -> 400
        bad_plan = dict(report["plan"])
        bad_plan["options"] = "bad"
        st_opt, _ = self.post("/api/v2/import/launchbox/apply", {"xml_path": str(lb_xml), "plan": bad_plan})
        self.assertEqual(st_opt, 400)
        # Non-object top-level options -> 400
        st_opt2, _ = self.post("/api/v2/import/launchbox/preview", {"xml_path": str(lb_xml), "options": ["bad"]})
        self.assertEqual(st_opt2, 400)
        # Full-plan stale source_digest inside plan -> 409
        stale_plan = dict(report["plan"])
        stale_plan["source_digest"] = "0" * 64
        st_sd1, _ = self.post("/api/v2/import/launchbox/apply", {"xml_path": str(lb_xml), "plan": stale_plan})
        self.assertEqual(st_sd1, 409)
        # Full-plan stale top-level source_digest -> 409
        st_sd2, _ = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(lb_xml), "plan": report["plan"], "source_digest": "0" * 64,
        })
        self.assertEqual(st_sd2, 409)
        # Full-plan stale state_revision -> 409
        st_rev, _ = self.post("/api/v2/import/launchbox/apply", {
            "xml_path": str(lb_xml), "plan": report["plan"], "state_revision": "0" * 64,
        })
        self.assertEqual(st_rev, 409)
        # Invalid XML on LaunchBox apply -> 400
        bad_xml = root / "broken_lb.xml"
        bad_xml.write_text("<LaunchBox><Game><Title>Unclosed", encoding="utf-8")
        st_bxml, _ = self.post("/api/v2/import/launchbox/apply", {"xml_path": str(bad_xml)})
        self.assertEqual(st_bxml, 400)
        # Legacy unreviewed LaunchBox apply (no plan, no review keys) still works
        st_leg, res_leg = self.post("/api/v2/import/launchbox/apply", {"xml_path": str(lb_xml)})
        self.assertEqual(st_leg, 200)
        self.assertEqual(res_leg["added"], 1)

        # ES-DE full-plan invalid plan, stale checks, invalid XML, and legacy apply
        esde_xml = root / "legacy_esde.xml"
        esde_xml.write_text(
            "<?xml version='1.0'?><gameList>"
            "<game><path>./roms/zelda.sfc</path><name>Zelda</name><id>z-1</id></game>"
            "</gameList>",
            encoding="utf-8",
        )
        st_ep, esde_plan = self.post("/api/v2/import/esde/preview", {"xml_path": str(esde_xml)})
        self.assertEqual(st_ep, 200)
        # Malformed plan object -> 400
        st_ep_bad, _ = self.post("/api/v2/import/esde/apply", {"xml_path": str(esde_xml), "plan": {"preview_token": ""}})
        self.assertEqual(st_ep_bad, 400)
        # Stale source_digest inside plan -> 409
        bad_esde_plan = dict(esde_plan)
        bad_esde_plan["source_digest"] = "0" * 64
        st_esd1, _ = self.post("/api/v2/import/esde/apply", {"xml_path": str(esde_xml), "plan": bad_esde_plan})
        self.assertEqual(st_esd1, 409)
        # Stale top-level source_digest -> 409
        st_esd2, _ = self.post("/api/v2/import/esde/apply", {
            "xml_path": str(esde_xml), "plan": esde_plan, "source_digest": "0" * 64,
        })
        self.assertEqual(st_esd2, 409)
        # Stale state_revision with full plan -> 409
        st_erev, _ = self.post("/api/v2/import/esde/apply", {
            "xml_path": str(esde_xml), "plan": esde_plan, "state_revision": "0" * 64,
        })
        self.assertEqual(st_erev, 409)
        # Invalid XML on ES-DE apply -> 400
        st_ebxml, _ = self.post("/api/v2/import/esde/apply", {"xml_path": str(bad_xml)})
        self.assertEqual(st_ebxml, 400)
        # Legacy unreviewed ES-DE apply -> 200
        st_eleg, res_eleg = self.post("/api/v2/import/esde/apply", {"xml_path": str(esde_xml)})
        self.assertEqual(st_eleg, 200)
        self.assertEqual(res_eleg["added"], 1)


if __name__ == "__main__":
    unittest.main()
