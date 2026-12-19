import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import app as app_module
import database as db
from soop_connector import CMD_BALLOON, ESC_TAB, SEP, build_packet, parse_packet


class TestSoopAutoExcel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db.DB_PATH = Path(self.tmpdir.name) / "test_soop.db"
        app_module.EXCEL_DIR = Path(self.tmpdir.name) / "EXCEL"
        db.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        self.client.close()
        self.tmpdir.cleanup()

    def test_soop_packet_roundtrip(self) -> None:
        body = f"{SEP}bj123{SEP}fan1{SEP}큰손팬{SEP}1004{SEP}1"
        pkt = build_packet(CMD_BALLOON, body)
        self.assertTrue(pkt.startswith(ESC_TAB))
        parsed = parse_packet(pkt)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["cmd"], CMD_BALLOON)
        self.assertEqual(parsed["parts"][3], "큰손팬")
        self.assertEqual(parsed["parts"][4], "1004")

    def test_auth_and_donation_flow(self) -> None:
        # Unauthenticated dashboard redirects to /login
        r = self.client.get("/", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "/login")

        # Login with seeded admin account
        r = self.client.post("/login", data={"username": "admin", "password": "1234"}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "/")

        # Simulate a jackpot donation (1004 is in default jackpot_digits) in digits mode
        self.client.post("/api/state", json={"active_mode": "hanbang_jackpot", "jackpot_enabled": "1", "jackpot_mode": "digits"})
        r = self.client.post(
            "/api/soop/simulate",
            json={"donor_name": "테스트플단", "donor_id": "fan_id_1", "amount": 1004, "sign": 1, "note": "멤버A 화이팅"},
        )
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["event"]["kind"], "jackpot")
        self.assertEqual(data["event"]["member_name"], "멤버A")

        # Verify snapshot reflects updated score and pladan
        snap = self.client.get("/api/snapshot").json()
        member_a = next(m for m in snap["members"] if m["name"] == "멤버A")
        member_b = next(m for m in snap["members"] if m["name"] == "멤버B")
        self.assertEqual(member_a["score"], 1004)
        self.assertEqual(snap["pladan"][0]["donor_name"], "테스트플단")

        # Inline edit: change donor_name, donor_id, amount=500, sign=-1, and move contribution to 멤버B
        donation_id = snap["donations"][0]["id"]
        patch_resp = self.client.patch(
            f"/api/donations/{donation_id}",
            json={
                "donor_name": "수정된닉네임",
                "donor_id": "new_id_99",
                "amount": 500,
                "sign": -1,
                "member_id": member_b["id"],
            },
        )
        self.assertEqual(patch_resp.status_code, 200)

        snap_after = self.client.get("/api/snapshot").json()
        member_a_after = next(m for m in snap_after["members"] if m["name"] == "멤버A")
        member_b_after = next(m for m in snap_after["members"] if m["name"] == "멤버B")
        self.assertEqual(member_a_after["score"], 0)
        self.assertEqual(member_b_after["score"], -500)
        self.assertEqual(snap_after["donations"][0]["donor_name"], "수정된닉네임")
        self.assertEqual(snap_after["donations"][0]["donor_id"], "new_id_99")

        # Update member info via PATCH /api/members/{id} with empty team
        m_patch = self.client.patch(
            f"/api/members/{member_b['id']}",
            json={"name": "멤버B수정", "team": "", "keyword": "B수정"},
        )
        self.assertEqual(m_patch.status_code, 200)
        snap_m = self.client.get("/api/snapshot").json()
        renamed = next(m for m in snap_m["members"] if m["id"] == member_b["id"])
        self.assertEqual(renamed["name"], "멤버B수정")
        self.assertEqual(renamed["team"], "")
        self.assertEqual(snap_m["donations"][0]["member_name"], "멤버B수정")

        # Verify real Excel (.xlsx) export with date in filename & saved in EXCEL folder
        xlsx_resp = self.client.get("/api/donations/export")
        self.assertEqual(xlsx_resp.status_code, 200)
        self.assertEqual(
            xlsx_resp.headers["content-type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertTrue(xlsx_resp.content.startswith(b"PK"))
        self.assertIn("soop_auto_excel_", xlsx_resp.headers["content-disposition"])
        saved_files = list(app_module.EXCEL_DIR.glob("soop_auto_excel_*.xlsx"))
        self.assertEqual(len(saved_files), 1)

        # Undo donation
        undo_resp = self.client.post("/api/donations/undo").json()
        self.assertTrue(undo_resp["ok"])
        snap2 = self.client.get("/api/snapshot").json()
        member_b2 = next(m for m in snap2["members"] if m["id"] == member_b["id"])
        self.assertEqual(member_b2["score"], 0)

        # Verify +1000 then -500 gives score=500 (기여도) and total_balloons=1500 (누적 풍개수)
        self.client.post("/api/soop/simulate", json={"donor_name": "팬1", "amount": 1000, "sign": 1, "member_id": member_a["id"]})
        self.client.post("/api/soop/simulate", json={"donor_name": "팬2", "amount": 500, "sign": -1, "member_id": member_a["id"]})
        snap_calc = self.client.get("/api/snapshot").json()
        member_a_calc = next(m for m in snap_calc["members"] if m["id"] == member_a["id"])
        self.assertEqual(member_a_calc["score"], 500)
        self.assertEqual(member_a_calc["total_balloons"], 1500)

        # Verify SOOP chat keyword auto-matching before balloon arrives
        import asyncio
        asyncio.run(app_module.on_soop_chat("채팅팬", "chat_fan_1", "에이 화이팅!"))
        asyncio.run(app_module.on_soop_balloon("채팅팬", "chat_fan_1", 200, "SOOP 별풍선"))
        snap_chat = self.client.get("/api/snapshot").json()
        latest_d = snap_chat["donations"][0]
        self.assertEqual(latest_d["member_name"], "멤버A")
        self.assertEqual(latest_d["note"], "에이 화이팅!")

        # Verify jackpot works in any mode when jackpot_enabled == 1, and disables when 0
        self.client.post("/api/state", json={"active_mode": "multi_excel", "jackpot_enabled": "1", "jackpot_mode": "digits", "jackpot_digits": "555"})
        r_general_on = self.client.post("/api/soop/simulate", json={"donor_name": "팬2b", "amount": 555, "sign": 1, "member_id": member_a["id"]}).json()
        self.assertEqual(r_general_on["event"]["kind"], "jackpot")

        self.client.post("/api/state", json={"active_mode": "hanbang_jackpot", "jackpot_enabled": "0", "jackpot_mode": "digits", "jackpot_digits": "555"})
        r_off = self.client.post("/api/soop/simulate", json={"donor_name": "팬3", "amount": 555, "sign": 1, "member_id": member_a["id"]}).json()
        self.assertEqual(r_off["event"]["kind"], "balloon")

        self.client.post("/api/state", json={"active_mode": "team_battle", "jackpot_enabled": "1", "jackpot_mode": "digits", "jackpot_digits": "555", "jackpot_rate_pct": "10"})
        # Normal donation adds 10% (50) to jackpot_pool
        self.client.post("/api/soop/simulate", json={"donor_name": "팬3b", "amount": 500, "sign": 1, "member_id": member_a["id"]})
        snap_pool = self.client.get("/api/snapshot").json()
        self.assertGreaterEqual(int(snap_pool["state"]["jackpot_pool"]), 50)
        r_on = self.client.post("/api/soop/simulate", json={"donor_name": "팬4", "amount": 555, "sign": 1, "member_id": member_a["id"]}).json()
        self.assertEqual(r_on["event"]["kind"], "jackpot")

        # Verify roulette tiered probability (10~99 = 0%, 100~500 = 100%)
        import json
        tiers_json = json.dumps([{"min": 10, "max": 99, "prob": 0}, {"min": 100, "max": 500, "prob": 100}])
        self.client.post("/api/state", json={"jackpot_enabled": "1", "jackpot_mode": "roulette", "jackpot_tiers": tiers_json})
        r_roul_miss = self.client.post("/api/soop/simulate", json={"donor_name": "룰렛팬50", "amount": 50, "sign": 1, "member_id": member_a["id"]}).json()
        self.assertTrue(r_roul_miss["event"]["roulette"])
        self.assertFalse(r_roul_miss["event"]["jackpot_hit"])

        r_roul_hit = self.client.post("/api/soop/simulate", json={"donor_name": "룰렛팬200", "amount": 200, "sign": 1, "member_id": member_a["id"]}).json()
        self.assertTrue(r_roul_hit["event"]["roulette"])
        self.assertTrue(r_roul_hit["event"]["jackpot_hit"])

        # Verify donations below min_balloon_count (10) are ignored
        r_small = self.client.post("/api/soop/simulate", json={"donor_name": "소액팬", "amount": 9, "sign": 1, "member_id": member_a["id"]}).json()
        self.assertTrue(r_small.get("ignored"))

        # Verify manual archive save, auto-save on reset, and archive restore
        save_resp = self.client.post("/api/archives").json()
        self.assertTrue(save_resp["ok"])
        reset_resp = self.client.post("/api/scores/reset").json()
        self.assertTrue(reset_resp["ok"])
        archives = self.client.get("/api/archives").json()["archives"]
        self.assertGreaterEqual(len(archives), 2)
        self.assertIn("초기화 자동 저장", archives[0]["label"])

        # Confirm scores are 0 after reset, then restore latest archive
        snap_zero = self.client.get("/api/snapshot").json()
        self.assertEqual(sum(m["score"] for m in snap_zero["members"]), 0)
        restore_resp = self.client.post(f"/api/archives/{archives[0]['id']}/restore").json()
        self.assertTrue(restore_resp["ok"])
        snap_restored = self.client.get("/api/snapshot").json()
        self.assertGreater(sum(m["score"] for m in snap_restored["members"]), 0)

        # Overlay page renders publicly
        ov = self.client.get("/overlay")
        self.assertEqual(ov.status_code, 200)
        self.assertIn("SOOP 자동 엑셀", ov.text)


if __name__ == "__main__":
    unittest.main()
