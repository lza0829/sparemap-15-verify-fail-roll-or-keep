"""对照与红线夹具：第一笔单独成功、半截回退同回、副卡同号、投影诚实、重启持久化、锁。"""
from __future__ import annotations
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support import ChainCase


class FirstReadbackControlTest(ChainCase):
    """第一笔单独读回成功对照：12 可读成功，与 13 失败范围分叉，不被误伤。"""

    def test_first_arm_success_is_independent_of_second_failure(self):
        svc = self.svc()
        chain = svc.open_chain(self.conn, self.primary, [12, 13], "只退第二笔")
        cid = chain["id"]
        r1 = svc.migrate_step(self.conn, cid, 12)
        v1 = svc.readback_step(self.conn, cid, 12)
        self.assertEqual(v1["verify"], "通过")
        phys12_after_first = self.map_row(self.primary, 12)["phys_no"]
        # 第二笔失败并只退第二笔后，12 终号纹丝不动。
        svc.migrate_step(self.conn, cid, 13)
        svc.readback_step(self.conn, cid, 13, inject_fail=True)
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        m12 = self.map_row(self.primary, 12)
        self.assertEqual(m12["phys_no"], phys12_after_first)
        self.assertEqual(m12["phys_no"], r1["new_phys"])
        self.assertEqual(self.audit(cid)["verdict"], "绿")


class HalfRollbackTest(ChainCase):
    """半截回退失败同回：事务整体放弃，活数据保持读回失败时的新号态。"""

    def test_half_fault_rolls_back_to_pre_rollback_watermark(self):
        svc = self.svc()
        cid, steps = self.run_chain_fail("整链", half=True)
        m12_new = self.map_row(self.primary, 12)["phys_no"]
        m13_new = self.map_row(self.primary, 13)["phys_no"]
        free_at_fail = self.free(self.primary)
        # 半截回退失败：未恢复任何行即拦截，结论落“回退失败”，活数据同回失败水位。
        out = svc.rollback_chain(self.conn, cid)
        self.assertTrue(out["aborted"])
        self.assertEqual(out["reclaimed_spares"], 0)
        # 同回后：两行仍是失败时的新号，备块空闲没有乱跳。
        self.assertEqual(self.map_row(self.primary, 12)["phys_no"], m12_new)
        self.assertEqual(self.map_row(self.primary, 13)["phys_no"], m13_new)
        self.assertEqual(self.free(self.primary), free_at_fail)
        chain = self.conn.execute("SELECT * FROM chain_ledgers WHERE id=?", (cid,)).fetchone()
        self.assertEqual(chain["status"], "回退失败")
        # 对拍承认半截同回，不报半改。
        verdict = self.audit(cid)
        codes = {i["code"]: i["verdict"] for i in verdict["items"]}
        self.assertEqual(codes.get("HALF_STATE"), "绿")
        # 故障已消费；再次正常回退可收敛到所听范围。
        out = svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        self.assertEqual(out["reclaimed_spares"], 2)
        self.assertEqual(self.audit(cid)["verdict"], "绿")


class SecondaryCardSideReadTest(ChainCase):
    """副卡同逻辑号：主卡链退全程旁读前后差记〇，副卡行不被带走。"""

    def test_secondary_same_lba_untouched(self):
        svc = self.svc()
        before = svc.side_read(self.conn, self.secondary, 12)
        before13 = svc.side_read(self.conn, self.secondary, 13)
        cid, _ = self.run_chain_fail("整链")
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        after = svc.side_read(self.conn, self.secondary, 12)
        after13 = svc.side_read(self.conn, self.secondary, 13)
        for b, a in ((before, after), (before13, after13)):
            self.assertEqual(a["phys_no"], b["phys_no"])
            self.assertEqual(a["generation"], b["generation"])
            self.assertEqual(a["payload"], b["payload"])
            self.assertEqual(a["delta"], 0)


class ProjectionHonestyTest(ChainCase):
    """核读失败投影不得把未回退逻辑号画成成功对齐。"""

    def test_projection_does_not_gild_unrolled_back_lba(self):
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        projs = [r for r in svc.chain_dashboard(self.conn, cid)["verify_projections"]
                 if r["kind"] == "读回失败投影"]
        p12 = [r["projection"] for r in projs if r["ref_id"] == 12][-1]
        p13 = [r["projection"] for r in projs if r["ref_id"] == 13][-1]
        self.assertIn("未回退", p12)
        self.assertNotIn("成功对齐", p12)
        self.assertIn("已回退", p13)
        self.assertEqual(self.audit(cid)["verdict"], "绿")


class SingleMigrateBagTest(ChainCase):
    """单迁15甲 与 链退册15 分袋：单迁 15 甲失败回退，旁号不得被改。"""

    def test_single_bag_failure_keeps_neighbor_lba_untouched(self):
        svc = self.svc()
        chain = svc.open_chain(self.conn, self.primary, [15], "只退第二笔", bag="单迁15甲")
        cid = chain["id"]
        neighbor_before = self.map_row(self.primary, 14)
        svc.migrate_step(self.conn, cid, 15)
        # 单迁只有一笔：制造它自己的读回失败（不抛异常，落失败回执与投影）后回退。
        svc.readback_step(self.conn, cid, 15, inject_fail=True)
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        neighbor_after = self.map_row(self.primary, 14)
        self.assertEqual((neighbor_after["phys_no"], neighbor_after["generation"]),
                         (neighbor_before["phys_no"], neighbor_before["generation"]))
        m15 = self.map_row(self.primary, 15)
        snap = json.loads(chain["pre_snapshot"])["15"]
        self.assertEqual((m15["phys_no"], m15["generation"]),
                         (snap["phys_no"], snap["generation"]))
        # 分袋可查。
        bags = {c["bag"] for c in svc.list_chains(self.conn)}
        self.assertIn("单迁15甲", bags)
        self.assertEqual(self.audit(cid)["verdict"], "绿")

    def test_single_bag_rejects_two_lbas(self):
        svc = self.svc()
        with self.assertRaises(Exception):
            svc.open_chain(self.conn, self.primary, [12, 13], "整链", bag="单迁15甲")


class RestartPersistenceTest(ChainCase):
    """进程重开后链退册15仍可读，三格与对拍结论不变。"""

    def test_ledger_survives_reopen(self):
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        self.conn.close()
        # 重开：新连接即新进程视角。
        from app.db import connect
        conn2 = connect()
        row = conn2.execute("SELECT * FROM chain_ledgers WHERE id=?", (cid,)).fetchone()
        self.assertIsNotNone(row)
        final_phys = json.loads(row["final_phys"])
        self.assertEqual(set(final_phys), {"12", "13"})
        self.assertEqual(row["reclaimed_spares"], 1)
        verdict = self.oracle().audit_chain(conn2, cid)
        self.assertEqual(verdict["verdict"], "绿")
        conn2.close()


class TableLockTest(ChainCase):
    """回退事务锁哪些表不写：持锁期间普通写路径 423，锁后放行。"""

    def test_normal_writes_blocked_while_rollback_lock_held(self):
        svc = self.svc()
        from app.services.chain import TableLock
        cid, _ = self.run_chain_fail("只退第二笔")
        from app.services.remap import write_lba
        with TableLock(self.conn, cid):
            with self.assertRaises(Exception) as cm:
                write_lba(self.conn, 12, "夹带写", cut=False)
            status = cm.exception.status_code if hasattr(cm.exception, "status_code") else None
            self.assertEqual(status, 423)
        # 锁释放后可写。
        write_lba(self.conn, 12, "锁后写", cut=False)
        self.conn.rollback()


class DashboardOrderTest(ChainCase):
    """同屏：页序=两次迁写->读回失败->映射两行->备块->迁迹->核读；回执拓印同窗可核。"""

    def test_dashboard_contains_all_screens_and_page_order(self):
        svc = self.svc()
        cid, _ = self.run_chain_fail("只退第二笔")
        svc.rollback_chain(self.conn, cid)
        self.conn.commit()
        dash = svc.chain_dashboard(self.conn, cid)
        self.assertEqual(len(dash["map_rows"]), 2)
        self.assertGreaterEqual(len(dash["spare_blocks"]), 1)
        self.assertTrue(dash["trail_pages"])
        self.assertTrue(dash["receipts"])
        self.assertTrue(dash["verify_projections"])
        kinds = [p["kind"] for p in dash["trail_pages"]]
        self.assertEqual(kinds[0], "开链")
        self.assertLess(kinds.index("迁写"), kinds.index("读回失败"))
        # 迁写回执与失败回执同窗。
        rk = {r["kind"] for r in dash["receipts"]}
        self.assertEqual(rk, {"迁写成功", "读回失败"})
        # 锁已释放。
        self.assertEqual(dash["table_locks"], [])


if __name__ == "__main__":
    unittest.main()
