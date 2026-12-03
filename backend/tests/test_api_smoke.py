"""HTTP 端到端冒烟：两种听法各走一遍完整 API 序列，并验证对拍端点。"""
from __future__ import annotations
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from starlette.testclient import TestClient


class ChainApiSmokeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SPAREMAP_DB"] = str(Path(self.tmp.name) / "api.db")
        os.environ["SPAREMAP_FAST"] = "1"
        for name in list(sys.modules):
            if name == "app" or name.startswith("app."):
                del sys.modules[name]
        from app.seed import seed_if_empty
        seed_if_empty()
        from app.config import DB_PATH
        from app.db import connect
        # 种子卡只有 0..11，补一张含逻辑号 12/13 的大卡（16 数据块 + 6 备块）。
        conn = connect()
        conn.execute("INSERT INTO media(name, data_count, spare_count, active, frozen) "
                     "VALUES ('链退大卡',16,6,'否','否')")
        mid = conn.execute("SELECT id FROM media WHERE name='链退大卡'").fetchone()["id"]
        for phys in range(16):
            conn.execute("INSERT INTO blocks(media_id, phys_no, kind, payload, wear, soft_hits) "
                         "VALUES (?,?, '在用', ?, 0,0)", (mid, phys, f"物{phys}"))
            conn.execute("INSERT INTO map_rows(media_id, lba, phys_no, generation, align) "
                         "VALUES (?,?,?,1,'对齐')", (mid, phys, phys))
        for off in range(6):
            conn.execute("INSERT INTO blocks(media_id, phys_no, kind, payload, wear, soft_hits) "
                         "VALUES (?,?, '备用','',0,0)", (mid, 16 + off))
        conn.commit()
        conn.close()
        from app.main import app
        self.client = TestClient(app)
        self.media_id = mid

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("SPAREMAP_DB", None)
        os.environ.pop("SPAREMAP_FAST", None)

    def _drive(self, policy):
        c = self.client
        r = c.post("/api/链退/开链", json={
            "media_id": self.media_id, "lbas": [12, 13], "policy": policy})
        self.assertEqual(r.status_code, 200, r.text)
        cid = r.json()["id"]
        c.post("/api/链退/迁写", json={"chain_id": cid, "lba": 12})
        self.assertEqual(c.post("/api/链退/读回",
                                json={"chain_id": cid, "lba": 12}).json()["verify"], "通过")
        c.post("/api/链退/迁写", json={"chain_id": cid, "lba": 13})
        v2 = c.post("/api/链退/读回",
                    json={"chain_id": cid, "lba": 13, "inject_fail": True}).json()
        self.assertEqual(v2["verify"], "失败")
        # 同屏：映射两行、备块、迁迹、回执、核读投影都在。
        dash = c.get(f"/api/链退/同屏/{cid}").json()
        self.assertEqual(len(dash["map_rows"]), 2)
        self.assertTrue(dash["receipts"] and dash["trail_pages"])
        rb = c.post("/api/链退/回退", json={"chain_id": cid}).json()
        audit = c.get(f"/api/链退/对拍/{cid}").json()
        self.assertEqual(audit["verdict"], "绿", audit)
        return cid, rb, dash

    def test_single_policy_over_http(self):
        _, rb, _ = self._drive("只退第二笔")
        self.assertEqual(rb["reclaimed_spares"], 1)
        self.assertEqual(set(rb["final_phys"]), {"12", "13"})

    def test_full_policy_over_http(self):
        _, rb, _ = self._drive("整链")
        self.assertEqual(rb["reclaimed_spares"], 2)

    def test_flip_policy_rejected_over_http(self):
        c = self.client
        r = c.post("/api/链退/开链", json={
            "media_id": self.media_id, "lbas": [12, 13], "policy": "只退第二笔"})
        cid = r.json()["id"]
        c.post("/api/链退/迁写", json={"chain_id": cid, "lba": 12})
        c.post("/api/链退/读回", json={"chain_id": cid, "lba": 12})
        c.post("/api/链退/迁写", json={"chain_id": cid, "lba": 13})
        c.post("/api/链退/读回", json={"chain_id": cid, "lba": 13, "inject_fail": True})
        resp = c.post("/api/链退/回退", json={"chain_id": cid, "policy": "整链"})
        self.assertEqual(resp.status_code, 409)

    def test_side_read_secondary_card(self):
        c = self.client
        media = c.get("/api/介质").json()
        secondary = next(m["id"] for m in media if m["name"] == "副卡")
        before = c.post("/api/链退/旁读",
                        json={"media_id": secondary, "lba": 0}).json()
        self.assertEqual(before["delta"], 0)


if __name__ == "__main__":
    unittest.main()
