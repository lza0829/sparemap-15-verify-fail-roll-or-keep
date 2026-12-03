"""两听法对称主路径：第二笔读回失败后，只退第二笔 / 整链回退各听一种。"""
from __future__ import annotations
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support import ChainCase


class SingleRollbackPolicyTest(ChainCase):
    """听：只退第二笔。13 回写前，12 保持新号可核，备块只收回第二笔。"""

    def test_second_readback_fail_then_single_rollback(self):
        svc = self.svc()
        cid, steps = self.run_chain_fail("只退第二笔")
        before12, before13 = steps["open"]["pre_snapshot"] and (
            __import__("json").loads(steps["open"]["pre_snapshot"])["12"],
            __import__("json").loads(steps["open"]["pre_snapshot"])["13"],
        )
        free_before = steps["open"]["spare_free_before"]

        # 失败当下：两行都已指新块。
        m12, m13 = self.map_row(self.primary, 12), self.map_row(self.primary, 13)
        self.assertNotEqual(m12["phys_no"], before12["phys_no"])
        self.assertNotEqual(m13["phys_no"], before13["phys_no"])
        self.assertEqual(steps["ver2"]["verify"], "失败")
        # 两笔成功迁写回执先入册，再出失败回执。
        receipts = svc.chain_dashboard(self.conn, cid)["receipts"]
        kinds = [r["kind"] for r in receipts]
        self.assertEqual(kinds.count("迁写成功"), 2)
        self.assertEqual(kinds[-1], "读回失败")

        out = svc.rollback_chain(self.conn, cid)
        self.conn.commit()

        # 13 必须回到迁写前物理号与代次。
        m13 = self.map_row(self.primary, 13)
        self.assertEqual((m13["phys_no"], m13["generation"]),
                         (before13["phys_no"], before13["generation"]))
        # 12 保持新号可核，不能被扯回旧号。
        m12 = self.map_row(self.primary, 12)
        self.assertEqual(m12["phys_no"], steps["mig1"]["new_phys"])
        self.assertEqual(m12["generation"], steps["mig1"]["generation"])

        # 备块只收回第二笔占用：相对失败定格水位的空闲差 = 1（第一笔占用仍在）。
        free_at_fail = steps["ver2"]["spare_free_at_fail"]
        self.assertEqual(out["reclaimed_spares"], 1)
        self.assertEqual(self.free(self.primary) - free_at_fail, 1)
        # 链退册三格同时支本听法。
        self.assertEqual(out["final_phys"]["12"], steps["mig1"]["new_phys"])
        self.assertEqual(out["final_phys"]["13"], before13["phys_no"])
        # 迁迹回退事件是单笔，不得写成整链。
        dash = svc.chain_dashboard(self.conn, cid)
        rb = [p["kind"] for p in dash["trail_pages"] if p["kind"] in ("单笔回退", "整链回退")]
        self.assertEqual(rb, ["单笔回退"])
        # 对拍全绿。
        verdict = self.audit(cid)
        self.assertEqual(verdict["verdict"], "绿", verdict)


class FullChainRollbackPolicyTest(ChainCase):
    """听：整链回退。12 与 13 都回写前，两笔新块都收回，落点都是旧号。"""

    def test_second_readback_fail_then_full_rollback(self):
        svc = self.svc()
        import json
        cid, steps = self.run_chain_fail("整链")
        snap = json.loads(steps["open"]["pre_snapshot"])

        out = svc.rollback_chain(self.conn, cid)
        self.conn.commit()

        for lba, st in ((12, steps["mig1"]), (13, steps["mig2"])):
            m = self.map_row(self.primary, lba)
            self.assertEqual((m["phys_no"], m["generation"]),
                             (snap[str(lba)]["phys_no"], snap[str(lba)]["generation"]))
            # 代次与物理号一起回，不许悬空。
            self.assertNotEqual(m["phys_no"], st["new_phys"])
        # 两笔新块占用都收回：相对失败水位的空闲差 = 2（回到开链前空闲）。
        free_at_fail = steps["ver2"]["spare_free_at_fail"]
        self.assertEqual(out["reclaimed_spares"], 2)
        self.assertEqual(self.free(self.primary) - free_at_fail, 2)
        # 三格同时支整链。
        self.assertEqual(out["final_phys"], {"12": snap["12"]["phys_no"],
                                             "13": snap["13"]["phys_no"]})
        dash = svc.chain_dashboard(self.conn, cid)
        rb = [p["kind"] for p in dash["trail_pages"] if p["kind"] in ("单笔回退", "整链回退")]
        self.assertEqual(rb, ["整链回退", "整链回退"])
        verdict = self.audit(cid)
        self.assertEqual(verdict["verdict"], "绿", verdict)


class PolicyFlipAndWrongAccountTest(ChainCase):
    """红线：一次只听一种；二轮不得翻听；错账组合对拍红。"""

    def test_cannot_flip_policy_at_rollback(self):
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        with self.assertRaises(Exception) as cm:
            svc.rollback_chain(self.conn, cid, policy="整链")
        self.assertIn("翻听", str(cm.exception.detail if hasattr(cm.exception, "detail") else cm.exception))

    def test_second_round_cannot_flip_listening(self):
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        svc.retry_round(self.conn, cid)
        # 第二轮再制造第二笔失败。
        svc.migrate_step(self.conn, cid, 12)
        svc.readback_step(self.conn, cid, 12)
        svc.migrate_step(self.conn, cid, 13)
        svc.readback_step(self.conn, cid, 13, inject_fail=True)
        with self.assertRaises(Exception) as cm:
            svc.rollback_chain(self.conn, cid, policy="整链")
        self.assertIn("翻听", str(cm.exception.detail if hasattr(cm.exception, "detail") else cm.exception))
        # 沿用原听法可以成功。
        out = svc.rollback_chain(self.conn, cid)
        self.assertEqual(out["policy"], "只退第二笔")
        self.assertEqual(self.audit(cid)["verdict"], "绿")

    def test_invalid_policy_rejected_at_open(self):
        svc = self.svc()
        with self.assertRaises(Exception):
            svc.open_chain(self.conn, self.primary, [12, 13], "各退各的")


if __name__ == "__main__":
    unittest.main()
