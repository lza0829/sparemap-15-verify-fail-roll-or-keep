"""对拍先红：缺读回校验、缺迁迹页、冻结/挤号冒充回退、错账组合一律红。"""
from __future__ import annotations
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support import ChainCase


class OracleRedFirstTest(ChainCase):
    def _codes(self, cid):
        return {i["code"]: i["verdict"] for i in self.audit(cid)["items"]}

    def test_missing_verify_readback_is_red(self):
        """缺读回校验：只迁写不核读，对拍先红。"""
        svc = self.svc()
        chain = svc.open_chain(self.conn, self.primary, [12, 13], "整链")
        cid = chain["id"]
        svc.migrate_step(self.conn, cid, 12)
        svc.migrate_step(self.conn, cid, 13)
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["VERIFY_MISSING"], "红")
        self.assertEqual(self.audit(cid)["verdict"], "红")

    def test_missing_trail_page_is_red(self):
        """缺迁迹页：偷偷删一页迁写页，回退范围不许靠映射估。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("整链")
        # 抹掉一页迁写迁迹页，模拟缺页介质。
        self.conn.execute(
            "DELETE FROM trail_pages WHERE chain_id=? AND kind='迁写' AND page_no=?",
            (cid, 2))
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["PAGE_MIG"], "红")
        self.assertEqual(self.audit(cid)["verdict"], "红")

    def test_missing_rollback_trail_event_is_red(self):
        """缺迁迹回退事件：映射虽回旧号，也不得只看映射估范围。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("整链")
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        # 删掉回退迁迹事件及其页关联。
        self.conn.execute(
            "DELETE FROM trail_pages WHERE chain_id=? AND kind IN ('单笔回退','整链回退')",
            (cid,))
        codes = self._codes(cid)
        self.assertEqual(codes["PAGE_ROLLBACK"], "红")
        self.assertEqual(self.audit(cid)["verdict"], "红")

    def test_freeze_or_squeeze_page_cannot_impersonate_rollback(self):
        """页序里插冻结/挤号/半截冒充回退范围：对拍红。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        # 伪造一页“挤号”塞进页序。
        self.conn.execute(
            "INSERT INTO trail_pages(chain_id, round_no, page_no, kind, lba, trail_event_id, at) "
            "VALUES (?,?,?,?,?,?,?)", (cid, 1, 99, "挤号", 13, None, "2026-12-03T00:00:00Z"))
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["PAGE_FAKE"], "红")

    def test_receipt_order_violation_is_red(self):
        """失败回执早于迁写回执：拓印次序红。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        # 正常次序：迁写(1)、迁写(2)、失败(3)。把第二笔迁写回执挪到失败回执之后，
        # 使 ORDER BY id 下出现“失败先于某笔迁写”，模拟乱序拓印。
        fail_id = self.conn.execute(
            "SELECT id FROM chain_receipts WHERE chain_id=? AND kind='读回失败'",
            (cid,)).fetchone()["id"]
        self.conn.execute(
            "UPDATE chain_receipts SET id=? WHERE chain_id=? AND kind='迁写成功' "
            "AND id=(SELECT MAX(id) FROM (SELECT id FROM chain_receipts WHERE chain_id=? AND kind='迁写成功'))",
            (fail_id + 1, cid, cid))
        codes = self._codes(cid)
        self.assertEqual(codes["RECEIPT_ORDER"], "红")

    def test_missing_map_refresh_projection_is_red(self):
        """缺映射刷新投影：对拍先红。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("整链")
        self.conn.execute("DELETE FROM verify_proj WHERE kind='映射'")
        codes = self._codes(cid)
        self.assertEqual(codes["MAP_REFRESH"], "红")

    def test_wrong_account_single_policy_but_12_dragged_back_is_red(self):
        """错账：听只退第二笔，12 却被拉回旧号 -> 终号组合矛盾，红。"""
        svc = self.svc()
        import json
        cid, steps = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        # 人为制造错账：把 12 也改回写前，并让台账三格跟着假记。
        snap = json.loads(steps["open"]["pre_snapshot"])
        self.conn.execute("UPDATE map_rows SET phys_no=?, generation=? WHERE media_id=? AND lba=12",
                          (snap["12"]["phys_no"], snap["12"]["generation"], self.primary))
        ledger = self.conn.execute("SELECT final_phys, final_gens FROM chain_ledgers WHERE id=?",
                                   (cid,)).fetchone()
        fp, fg = json.loads(ledger["final_phys"]), json.loads(ledger["final_gens"])
        fp["12"], fg["12"] = snap["12"]["phys_no"], snap["12"]["generation"]
        self.conn.execute("UPDATE chain_ledgers SET final_phys=?, final_gens=? WHERE id=?",
                          (json.dumps(fp, ensure_ascii=False), json.dumps(fg), cid))
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["SCOPE_12"], "红")
        self.assertEqual(self.audit(cid)["verdict"], "红")

    def test_wrong_account_full_policy_but_12_still_new_is_red(self):
        """错账：听整链，12 仍停新号且被记成功 -> 红。"""
        svc = self.svc()
        cid, steps = self.run_chain_fail("整链")
        # 只回 13 却按整链结案。
        chain = self.conn.execute("SELECT * FROM chain_ledgers WHERE id=?", (cid,)).fetchone()
        svc.rollback_chain(self.conn, cid)
        # 再把 12 搬回新号，制造“整链回退却12仍新号成功”。
        self.conn.execute("UPDATE map_rows SET phys_no=?, generation=? WHERE media_id=? AND lba=12",
                          (steps["mig1"]["new_phys"], steps["mig1"]["generation"], self.primary))
        import json
        ledger = self.conn.execute("SELECT * FROM chain_ledgers WHERE id=?", (cid,)).fetchone()
        fp, fg = json.loads(ledger["final_phys"]), json.loads(ledger["final_gens"])
        fp["12"], fg["12"] = steps["mig1"]["new_phys"], steps["mig1"]["generation"]
        self.conn.execute("UPDATE chain_ledgers SET final_phys=?, final_gens=? WHERE id=?",
                          (json.dumps(fp, ensure_ascii=False), json.dumps(fg), cid))
        self.conn.commit()
        audit = self.audit(cid)
        bad = [i["code"] for i in audit["items"] if i["verdict"] == "红"]
        self.assertTrue(any(c.startswith("FINAL_12") or c == "EVENT_SCOPE" or c == "SPARE_DELTA"
                            for c in bad), bad)
        self.assertEqual(audit["verdict"], "红")

    def test_spare_free_jump_is_red(self):
        """备块空闲乱跳：收回笔数与空闲差不符 -> 红。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        # 额外释放一个无关备块，制造空闲乱跳。
        self.conn.execute(
            "UPDATE blocks SET kind='备用' WHERE id=(SELECT id FROM blocks WHERE media_id=? "
            "AND kind='残留' LIMIT 1)", (self.primary,))
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["SPARE_DELTA"], "红")

    def test_generation_dangling_is_red(self):
        """只回物理号、代次悬空 -> 红。"""
        svc = self.svc()
        import json
        cid, steps = self.run_chain_fail("整链")
        svc.rollback_chain(self.conn, cid)
        # 回退后物理号已是旧号；把 12 的代次留在新代次，制造“物回代不回”的悬空。
        self.conn.execute("UPDATE map_rows SET generation=? WHERE media_id=? AND lba=12",
                          (steps["mig1"]["generation"], self.primary))
        ledger = self.conn.execute("SELECT * FROM chain_ledgers WHERE id=?", (cid,)).fetchone()
        fg = json.loads(ledger["final_gens"])
        fg["12"] = steps["mig1"]["generation"]
        self.conn.execute("UPDATE chain_ledgers SET final_gens=? WHERE id=?",
                          (json.dumps(fg, ensure_ascii=False), cid))
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["GEN_DANGLE_12"], "红")
        self.assertEqual(self.audit(cid)["verdict"], "红")

    def test_two_arms_done_is_not_acceptance(self):
        """禁止把「两臂各自做完就算对」写成验收：无收口页则红。"""
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        self.conn.execute(
            "DELETE FROM trail_pages WHERE chain_id=? AND kind LIKE '%收口'", (cid,))
        self.conn.commit()
        codes = self._codes(cid)
        self.assertEqual(codes["CLOSURE"], "红")


if __name__ == "__main__":
    unittest.main()
