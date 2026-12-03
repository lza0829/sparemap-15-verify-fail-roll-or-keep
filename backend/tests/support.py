"""验收测试公共夹具：独立临时库，含主卡（逻12/13 可迁）与副卡（同号旁读）。"""
from __future__ import annotations
import os
import sys
import tempfile
import unittest
from pathlib import Path


class ChainCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "chain15.db"
        os.environ["SPAREMAP_DB"] = str(self.db_path)
        os.environ["SPAREMAP_FAST"] = "1"
        # discover 模式下多类共用进程：清掉 app.* 缓存，强制 config 按本用例库路径重求值，
        # 否则会拿到上一用例已销毁临时目录的陈旧 DB_PATH（unable to open database file）。
        for name in list(sys.modules):
            if name == "app" or name.startswith("app."):
                del sys.modules[name]
        # 延迟导入，确保 config 读到本用例的库路径。
        from app.db import connect, init_schema
        self.conn = connect()
        init_schema(self.conn)
        self._seed()
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()
        os.environ.pop("SPAREMAP_DB", None)
        os.environ.pop("SPAREMAP_FAST", None)

    def _seed(self):
        c = self.conn
        # 主卡：16 个数据块（含逻辑号 12..15）+ 6 备块；副卡：16 数据 + 3 备块。
        c.execute("INSERT INTO media(name, data_count, spare_count, active, frozen) "
                  "VALUES ('主卡',16,6,'是','否')")
        self.primary = c.execute("SELECT id FROM media WHERE name='主卡'").fetchone()["id"]
        c.execute("INSERT INTO media(name, data_count, spare_count, active, frozen) "
                  "VALUES ('副卡',16,3,'否','否')")
        self.secondary = c.execute("SELECT id FROM media WHERE name='副卡'").fetchone()["id"]
        for media_id, data_n, spare_n in ((self.primary, 16, 6), (self.secondary, 16, 3)):
            for phys in range(data_n):
                c.execute("INSERT INTO blocks(media_id, phys_no, kind, payload, wear, soft_hits) "
                          "VALUES (?,?, '在用', ?, 0, 0)",
                          (media_id, phys, f"卡{media_id}物{phys}"))
                c.execute("INSERT INTO map_rows(media_id, lba, phys_no, generation, align) "
                          "VALUES (?,?,?,1,'对齐')", (media_id, phys, phys))
            for off in range(spare_n):
                c.execute("INSERT INTO blocks(media_id, phys_no, kind, payload, wear, soft_hits) "
                          "VALUES (?,?, '备用', '', 0, 0)",
                          (media_id, data_n + off))
        c.execute("INSERT INTO block_rules(pick, exhausted, soft_limit, scrub, wear_limit) "
                  "VALUES ('最小空闲号','拒写',3,'入队擦',99)")

    # -- 常用编排 -------------------------------------------------------
    def svc(self):
        from app.services import chain
        return chain

    def oracle(self):
        from app.services import oracle
        return oracle

    def map_row(self, media_id, lba):
        r = self.conn.execute(
            "SELECT * FROM map_rows WHERE media_id=? AND lba=?", (media_id, lba)).fetchone()
        return dict(r)

    def block(self, media_id, phys):
        r = self.conn.execute(
            "SELECT * FROM blocks WHERE media_id=? AND phys_no=?", (media_id, phys)).fetchone()
        return dict(r)

    def free(self, media_id):
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM blocks WHERE media_id=? AND kind='备用'",
            (media_id,)).fetchone()["n"]

    def run_chain_fail(self, policy, lbas=(12, 13), half=False):
        """标准路径：开链抄旧号 -> 迁12 -> 读回12成功 -> 迁13 -> 制造13读回失败。"""
        svc = self.svc()
        chain = svc.open_chain(self.conn, self.primary, list(lbas), policy)
        cid = chain["id"]
        if half:
            svc.arm_fault(self.conn, "半截回退", cid, "半截水位同回")
        first, second = lbas
        r1 = svc.migrate_step(self.conn, cid, first)
        v1 = svc.readback_step(self.conn, cid, first)
        r2 = svc.migrate_step(self.conn, cid, second)
        v2 = svc.readback_step(self.conn, cid, second, inject_fail=True)
        self.conn.commit()
        return cid, {"open": chain, "mig1": r1, "ver1": v1,
                     "mig2": r2, "ver2": v2}

    def audit(self, cid):
        return self.oracle().audit_chain(self.conn, cid)
