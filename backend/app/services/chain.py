"""链级迁写与两听法回退（链退册15）。

术语对照（验收规格 -> 本系统）：
  逻辑号 12/13        -> map_rows.lba
  物理号/代次         -> map_rows.phys_no / map_rows.generation
  备块                -> blocks.kind='备用'
  迁迹                -> trail_events + trail_pages（页序，两笔迁写/读回失败/映射两行/备块/迁迹/核读）
  核读失败投影        -> verify_proj(kind='读回失败投影')
  读写回执拓印        -> chain_receipts（成功迁写回执先入册，再制造读回失败；同窗可核）
  链退册15            -> chain_ledgers，另增三格 final_phys(12终号/13终号)、reclaimed_spares(收回备块数)
  两听法              -> policy='只退第二笔' 或 '整链'，一次只听一种，开链定调、二轮不得翻听
"""
from __future__ import annotations
import json
import threading
from fastapi import HTTPException

from app.services.common import now_iso, row_dict
from app.services.remap import (
    block_at, map_of, media_one, pick_spare, rules_one, _log, _proj, _trail,
)

# 回退事务期间禁写的表：历史页/回执只许读不许改，映射与备块由本事务独占。
LOCKED_TABLES = ("map_rows", "blocks", "trail_events", "trail_pages",
                 "chain_receipts", "verify_proj", "chain_ledgers")
# 真正的回退事件种类白名单：冻结/挤号/半截都不是回退，禁止冒充回退范围。
ROLLBACK_KINDS = ("单笔回退", "整链回退")
MIGRATION_KINDS = ("迁写", "磨损先迁")
VALID_POLICIES = ("只退第二笔", "整链")
BAGS = ("链退册15", "单迁15甲")

_lock_guard = threading.RLock()


class ChainError(HTTPException):
    pass


# ---------------------------------------------------------------- 基础工具

def _jload(value, default):
    if not value:
        return default
    return json.loads(value)


def _jdump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def spare_free_count(conn, media_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM blocks WHERE media_id=? AND kind='备用'",
        (media_id,),
    ).fetchone()["n"]


def _get_chain(conn, chain_id: int):
    row = conn.execute("SELECT * FROM chain_ledgers WHERE id=?", (chain_id,)).fetchone()
    if row is None:
        raise ChainError(404, f"链退册{chain_id}不在")
    return row


def _get_media(conn, media_id: int):
    row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    if row is None:
        raise ChainError(404, "介质不在")
    return row


def _next_page(conn, chain_id: int, round_no: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(page_no),0)+1 AS p FROM trail_pages WHERE chain_id=? AND round_no=?",
        (chain_id, round_no),
    ).fetchone()
    return row["p"]


def _page(conn, chain_id: int, round_no: int, kind: str, lba, trail_event_id) -> int:
    """迁迹页严格按调用次序编页，中途不许插冻结/挤号冒充。"""
    page_no = _next_page(conn, chain_id, round_no)
    cur = conn.execute(
        "INSERT INTO trail_pages(chain_id, round_no, page_no, kind, lba, trail_event_id, at) "
        "VALUES (?,?,?,?,?,?,?)",
        (chain_id, round_no, page_no, kind, lba, trail_event_id, now_iso()),
    )
    return cur.lastrowid


def _receipt(conn, chain_id: int, round_no: int, kind: str, lba, phys, gen,
             payload: str) -> int:
    imprint = f"链{chain_id}-轮{round_no}-{kind}-逻{lba}-物{phys}-代{gen}-{now_iso()}"
    cur = conn.execute(
        "INSERT INTO chain_receipts(chain_id, round_no, kind, lba, phys_no, generation, imprint, payload, at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (chain_id, round_no, kind, lba, phys, gen, imprint, payload, now_iso()),
    )
    return cur.lastrowid


def _fault_armed(conn, kind: str, chain_id) -> bool:
    row = conn.execute(
        "SELECT id FROM fault_injects WHERE kind=? AND armed='是' AND "
        "(chain_id IS ? OR chain_id=?) ORDER BY id LIMIT 1",
        (kind, chain_id, chain_id),
    ).fetchone()
    return row is not None


def _consume_fault(conn, kind: str, chain_id) -> None:
    conn.execute(
        "UPDATE fault_injects SET armed='否' WHERE kind=? AND armed='是' AND "
        "(chain_id IS ? OR chain_id=?)",
        (kind, chain_id, chain_id),
    )


# ---------------------------------------------------------------- 表锁

class TableLock:
    """进程内表锁；回退事务期间持锁，其他写操作撞上即 423，不允许夹带写。"""

    def __init__(self, conn, chain_id: int, mode: str = "独占"):
        self.conn = conn
        self.chain_id = chain_id
        self.mode = mode
        self.held: list[str] = []

    def __enter__(self):
        with _lock_guard:
            existing = conn_table_locks(self.conn)
            if existing:
                owner = existing[0]["chain_id"]
                if owner != self.chain_id:
                    raise ChainError(423, f"表正被链{owner}锁住，禁止夹带写")
            for name in LOCKED_TABLES:
                self.conn.execute(
                    "INSERT INTO table_locks(table_name, chain_id, mode, at) VALUES (?,?,?,?)",
                    (name, self.chain_id, self.mode, now_iso()),
                )
                self.held.append(name)
        return self

    def __exit__(self, exc_type, exc, tb):
        with _lock_guard:
            for name in self.held:
                self.conn.execute(
                    "DELETE FROM table_locks WHERE table_name=? AND chain_id=?",
                    (name, self.chain_id),
                )
        return False


def conn_table_locks(conn) -> list[dict]:
    return [row_dict(r) for r in conn.execute(
        "SELECT * FROM table_locks ORDER BY id").fetchall()]


def assert_no_write_while_locked(conn, table_name: str, chain_id=None) -> None:
    """非链事务写入口的红线检查：回退持锁期间，旁写一律拒。"""
    row = conn.execute(
        "SELECT chain_id FROM table_locks WHERE table_name=? LIMIT 1",
        (table_name,),
    ).fetchone()
    if row is not None and (chain_id is None or row["chain_id"] != chain_id):
        raise ChainError(423, f"表{table_name}在链{row['chain_id']}回退事务内，不写")


# ---------------------------------------------------------------- 开链

def open_chain(conn, media_id: int, lbas: list[int], policy: str,
               bag: str = "链退册15") -> dict:
    if policy not in VALID_POLICIES:
        raise ChainError(400, f"听法必须是 {VALID_POLICIES} 之一，一次只听一种")
    if bag not in BAGS:
        raise ChainError(400, f"袋别必须是 {BAGS} 之一")
    if len(lbas) != len(set(lbas)):
        raise ChainError(400, "链内逻辑号重复")
    media = _get_media(conn, media_id)
    # 单迁15甲 与 链退册15 分袋：单迁夹具只放一个逻辑号，旁号不得被改。
    if bag == "单迁15甲" and len(lbas) != 1:
        raise ChainError(400, "单迁15甲只装一个逻辑号")
    snapshot = {}
    for lba in lbas:
        mapped = map_of(conn, media_id, lba)
        if mapped is None:
            raise ChainError(404, f"逻辑号{lba}不在盘上")
        block = block_at(conn, media_id, mapped["phys_no"])
        if block is None or block["kind"] == "备用":
            raise ChainError(409, f"逻辑号{lba}写前状态不成立")
        snapshot[str(lba)] = {
            "phys_no": mapped["phys_no"],
            "generation": mapped["generation"],
            "align": mapped["align"],
            "payload": block["payload"],
            "block_kind": block["kind"],
        }
    free_before = spare_free_count(conn, media_id)
    if free_before < len(lbas):
        raise ChainError(409, "备块空闲不够开链，禁止挤号冒充")
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO chain_ledgers(media_id, bag, lbas, step_order, policy, pre_snapshot, "
        "spare_free_before, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (media_id, bag, _jdump(lbas), _jdump([]), policy, _jdump(snapshot),
         free_before, "已开链", now, now),
    )
    chain_id = cur.lastrowid
    _trail(conn, media_id, "开链", None, None, None,
           f"链退册{chain_id}袋{bag}听[{policy}]抄写前旧号{_jdump(snapshot)}")
    _page(conn, chain_id, 1, "开链", None, conn.execute(
        "SELECT MAX(id) AS i FROM trail_events").fetchone()["i"])
    return row_dict(_get_chain(conn, chain_id))


# ---------------------------------------------------------------- 迁写一笔

def migrate_step(conn, chain_id: int, lba: int, payload: str | None = None) -> dict:
    """链内迁写一笔：成功迁写回执拓印先入册，再谈读回。"""
    chain = _get_chain(conn, chain_id)
    if chain["status"] in ("已回退", "回退失败"):
        raise ChainError(409, "链已结案，不能再迁写")
    media_id = chain["media_id"]
    lbas = _jload(chain["lbas"], [])
    if lba not in lbas:
        raise ChainError(400, f"逻辑号{lba}不属于链{chain_id}")
    order = _jload(chain["step_order"], [])
    if lba in order:
        raise ChainError(409, f"逻辑号{lba}已迁写过，页序不许重号")
    round_no = chain["round_no"]
    mapped = map_of(conn, media_id, lba)
    block = block_at(conn, media_id, mapped["phys_no"])
    if payload is None:
        payload = block["payload"] or f"链{chain_id}逻{lba}"
    old_phys = mapped["phys_no"]
    old_gen = mapped["generation"]

    spare = pick_spare(conn, media_id)
    if spare is None:
        raise ChainError(409, "备块已尽，链内禁止挤号冒充回退范围")
    # 真正搬数据：新块在用、旧块残留（等擦），映射刷物理号+代次+对齐。
    conn.execute(
        "UPDATE blocks SET kind='在用', payload=?, wear=wear+1, soft_hits=0 WHERE id=?",
        (payload, spare["id"]),
    )
    if block["kind"] == "在用":
        conn.execute("UPDATE blocks SET kind='残留' WHERE id=?", (block["id"],))
    new_phys = spare["phys_no"]
    new_gen = old_gen + 1
    conn.execute(
        "UPDATE map_rows SET phys_no=?, generation=?, align='对齐' WHERE id=?",
        (new_phys, new_gen, mapped["id"]),
    )
    _log(conn, media_id, "写", lba, new_phys, payload, "链迁写")
    _trail(conn, media_id, "迁写", lba, old_phys, new_phys,
           f"链{chain_id}代{old_gen}->{new_gen}")
    trail_id = conn.execute("SELECT MAX(id) AS i FROM trail_events").fetchone()["i"]
    _page(conn, chain_id, round_no, "迁写", lba, trail_id)
    # 映射刷新证据：缺这页投影，对拍先红。
    _proj(conn, media_id, "映射", lba, f"逻{lba}→物{new_phys}")
    # 成功迁写回执物理号拓印先入册（红线性顺序）。
    receipt_id = _receipt(conn, chain_id, round_no, "迁写成功", lba,
                          new_phys, new_gen, payload)
    order.append(lba)
    conn.execute(
        "UPDATE chain_ledgers SET step_order=?, status='迁写中', updated_at=? WHERE id=?",
        (_jdump(order), now_iso(), chain_id),
    )
    return {
        "chain_id": chain_id, "lba": lba,
        "old_phys": old_phys, "new_phys": new_phys,
        "generation": new_gen, "receipt_id": receipt_id,
        "spare_free": spare_free_count(conn, media_id),
    }


# ---------------------------------------------------------------- 读回校验

def readback_step(conn, chain_id: int, lba: int, inject_fail: bool = False) -> dict:
    """链内读回校验。inject_fail 或故障注入命中即制造失败，并出失败回执+失败投影。"""
    chain = _get_chain(conn, chain_id)
    media_id = chain["media_id"]
    round_no = chain["round_no"]
    order = _jload(chain["step_order"], [])
    if lba not in order:
        raise ChainError(409, "还没迁写就读回，页序红")
    mapped = map_of(conn, media_id, lba)
    block = block_at(conn, media_id, mapped["phys_no"])
    want_fail = inject_fail or _fault_armed(conn, "读回失败", chain_id)
    if want_fail:
        _consume_fault(conn, "读回失败", chain_id)
        # 读回失败：映射仍指新块（两行可能都已指新块），投影如实记失败。
        _proj(conn, media_id, "读回", lba, "失败")
        _trail(conn, media_id, "读回失败", lba, mapped["phys_no"], None,
               f"链{chain_id}逻{lba}物{mapped['phys_no']}读回不符")
        trail_id = conn.execute("SELECT MAX(id) AS i FROM trail_events").fetchone()["i"]
        _page(conn, chain_id, round_no, "读回失败", lba, trail_id)
        receipt_id = _receipt(conn, chain_id, round_no, "读回失败", lba,
                              mapped["phys_no"], mapped["generation"],
                              block["payload"] if block else "")
        # 核读失败投影：只陈述事实，绝不把未回退的逻辑号画成成功对齐。
        _proj(conn, media_id, "读回失败投影", lba,
              f"逻{lba}读回失败·当前物{mapped['phys_no']}·待回退·未宣称成功对齐")
        # 定格失败时的备块空闲水位：回退动作造成的空闲增量必须等于收回笔数。
        free_at_fail = spare_free_count(conn, media_id)
        conn.execute(
            "UPDATE chain_ledgers SET status='读回失败', failed_lba=?, fail_receipt_id=?, "
            "spare_free_at_fail=?, updated_at=? WHERE id=?",
            (lba, receipt_id, free_at_fail, now_iso(), chain_id),
        )
        return {"chain_id": chain_id, "lba": lba, "verify": "失败",
                "phys_no": mapped["phys_no"], "generation": mapped["generation"],
                "receipt_id": receipt_id, "spare_free_at_fail": free_at_fail}
    # 正常读回：以映射指向块的真实载荷核对。
    ok = block is not None and block["payload"] != "" and mapped["align"] == "对齐"
    _proj(conn, media_id, "读回", lba, "通过" if ok else "失败")
    _page(conn, chain_id, round_no, "核读", lba, None)
    if not ok:
        raise ChainError(409, f"逻{lba}读回自然失败，请走失败注入路径")
    conn.execute("UPDATE chain_ledgers SET updated_at=? WHERE id=?", (now_iso(), chain_id))
    return {"chain_id": chain_id, "lba": lba, "verify": "通过",
            "phys_no": mapped["phys_no"], "generation": mapped["generation"]}


# ---------------------------------------------------------------- 回退

def _restore_one(conn, chain, lba: int, round_no: int, kind: str) -> dict:
    """把一个逻辑号的物理号列与代次列一起恢复到写前；返回收回的物理号。"""
    media_id = chain["media_id"]
    snap = _jload(chain["pre_snapshot"], {})[str(lba)]
    mapped = map_of(conn, media_id, lba)
    new_phys = mapped["phys_no"]
    new_gen = mapped["generation"]
    # 代次列与物理号列必须一起回，禁止只回物理号代次悬空。
    conn.execute(
        "UPDATE map_rows SET phys_no=?, generation=?, align=? WHERE id=?",
        (snap["phys_no"], snap["generation"], snap["align"], mapped["id"]),
    )
    # 收回该笔占用的新块：只收回本笔范围，空闲差必须等于所听收回笔数。
    new_block = block_at(conn, media_id, new_phys)
    if new_block is not None:
        conn.execute(
            "UPDATE blocks SET kind='备用', payload='', soft_hits=0 WHERE id=?",
            (new_block["id"],),
        )
    # 写前旧块恢复原态（残留 -> 在用，带回原载荷）。
    old_block = block_at(conn, media_id, snap["phys_no"])
    if old_block is not None:
        conn.execute(
            "UPDATE blocks SET kind=?, payload=? WHERE id=?",
            (snap["block_kind"], snap["payload"], old_block["id"]),
        )
    _trail(conn, media_id, kind, lba, new_phys, snap["phys_no"],
           f"链{chain['id']}逻{lba}物{new_phys}代{new_gen}回写前物{snap['phys_no']}代{snap['generation']}")
    trail_id = conn.execute("SELECT MAX(id) AS i FROM trail_events").fetchone()["i"]
    _page(conn, chain["id"], round_no, kind, lba, trail_id)
    return {"lba": lba, "reclaimed_phys": new_phys,
            "final_phys": snap["phys_no"], "final_gen": snap["generation"]}


def rollback_chain(conn, chain_id: int, policy: str | None = None) -> dict:
    """第二笔读回失败后的回退。一次只听一种，听谁由链台账 policy 定，二轮不得翻听。"""
    chain = _get_chain(conn, chain_id)
    if chain["status"] not in ("读回失败", "回退失败"):
        raise ChainError(409, "只有读回失败/回退失败态才能回退")
    chosen = policy or chain["policy"]
    if chosen not in VALID_POLICIES:
        raise ChainError(400, "听法不合法")
    if policy is not None and policy != chain["policy"]:
        # 连续两次制造第二笔失败，第二轮不得翻听。
        raise ChainError(409,
                         f"链{chain_id}开链定调[{chain['policy']}]，不得翻听[{policy}]")
    round_no = chain["round_no"]
    lbas = _jload(chain["lbas"], [])
    failed_lba = chain["failed_lba"]

    # 事务边界：独占锁包住映射/备块/迁迹/回执/投影，期间这些表不接受夹带写。
    with TableLock(conn, chain_id):
        if chosen == "只退第二笔":
            targets = [failed_lba]
            kind = "单笔回退"
            scope_label = "单笔"
        else:
            targets = list(lbas)
            kind = "整链回退"
            scope_label = "整链"
        # 半截水位链退半15同回写前：故障注入表是唯一事实源；命中则先于任何 restore 拦截，
        # 不恢复任何映射/块行，只在同事务落“回退失败”结论——活数据天然停在失败时新号水位。
        if _fault_armed(conn, "半截回退", chain_id):
            _consume_fault(conn, "半截回退", chain_id)
            _trail(conn, chain["media_id"], "半截回退失败", None, None, None,
                   f"链{chain_id}回退未动手即中断，活数据同回失败水位")
            trail_id = conn.execute("SELECT MAX(id) AS i FROM trail_events").fetchone()["i"]
            _page(conn, chain_id, round_no, "半截回退失败", None, trail_id)
            conn.execute(
                "UPDATE chain_ledgers SET half_fault='已触发', status='回退失败', "
                "last_rollback_event=?, updated_at=? WHERE id=?",
                (trail_id, now_iso(), chain_id))
            return {
                "chain_id": chain_id, "policy": chosen, "aborted": True,
                "reason": "半截回退失败：未恢复任何行，数据同回读回失败水位",
                "reclaimed_spares": 0,
                "spare_free_at_fail": chain["spare_free_at_fail"],
                "spare_free_after": spare_free_count(conn, chain["media_id"]),
                "restored": [],
            }
        restored = []
        for lba in targets:
            restored.append(_restore_one(conn, chain, lba, round_no, kind))

        reclaimed = len(restored)
        final_phys = {}
        final_gens = {}
        for lba in lbas:
            mapped = map_of(conn, chain["media_id"], lba)
            final_phys[str(lba)] = mapped["phys_no"]
            final_gens[str(lba)] = mapped["generation"]
        free_after = spare_free_count(conn, chain["media_id"])
        # 备块空闲差（相对失败定格水位）必须等于所听收回笔数，禁止空闲乱跳。
        base_free = chain["spare_free_at_fail"]
        if base_free is None:
            base_free = chain["spare_free_before"]
        if free_after - base_free != reclaimed:
            raise ChainError(500,
                             f"备块空闲差{free_after - base_free}≠收回笔数{reclaimed}")
        last_event_id = conn.execute("SELECT MAX(id) AS i FROM trail_events").fetchone()["i"]
        conn.execute(
            "UPDATE chain_ledgers SET status='已回退', final_phys=?, final_gens=?, "
            "reclaimed_spares=?, policy_locked='是', last_rollback_event=?, updated_at=? WHERE id=?",
            (_jdump(final_phys), _jdump(final_gens), reclaimed,
             last_event_id, now_iso(), chain_id),
        )
        # 回退后的核读失败投影收口：已回退号标旧号落点，未回退号绝不能画成成功对齐。
        for lba in lbas:
            mapped = map_of(conn, chain["media_id"], lba)
            if lba in targets:
                note = f"逻{lba}已回退·落点物{mapped['phys_no']}代{mapped['generation']}·回退范围{scope_label}"
            else:
                note = (f"逻{lba}未回退·保持新号物{mapped['phys_no']}代{mapped['generation']}"
                        "·核读曾成功·失败投影不宣称其对齐结论")
            _proj(conn, chain["media_id"], "读回失败投影", lba, note)
        _page(conn, chain_id, round_no, f"{kind}收口", None, last_event_id)

    return {
        "chain_id": chain_id, "policy": chosen, "restored": restored,
        "reclaimed_spares": reclaimed,
        "spare_free_before": chain["spare_free_before"],
        "spare_free_at_fail": base_free,
        "spare_free_after": free_after,
        "final_phys": final_phys, "final_gens": final_gens,
    }


def retry_round(conn, chain_id: int) -> dict:
    """整链回退后开第二轮：重抄写前旧号（此刻旧号即当前号），第二轮沿用同一听法。"""
    chain = _get_chain(conn, chain_id)
    if chain["status"] != "已回退":
        raise ChainError(409, "只有已回退链能开第二轮")
    media_id = chain["media_id"]
    lbas = _jload(chain["lbas"], [])
    snapshot = {}
    for lba in lbas:
        mapped = map_of(conn, media_id, lba)
        block = block_at(conn, media_id, mapped["phys_no"])
        snapshot[str(lba)] = {
            "phys_no": mapped["phys_no"],
            "generation": mapped["generation"],
            "align": mapped["align"],
            "payload": block["payload"],
            "block_kind": block["kind"],
        }
    new_round = chain["round_no"] + 1
    conn.execute(
        "UPDATE chain_ledgers SET round_no=?, status='已开链', pre_snapshot=?, "
        "step_order=?, final_phys='', final_gens='', reclaimed_spares=0, "
        "failed_lba=NULL, fail_receipt_id=NULL, spare_free_at_fail=NULL, "
        "half_fault='否', spare_free_before=?, updated_at=? WHERE id=?",
        (new_round, _jdump(snapshot), _jdump([]),
         spare_free_count(conn, media_id), now_iso(), chain_id),
    )
    _trail(conn, media_id, "开链", None, None, None,
           f"链{chain_id}第{new_round}轮仍听[{chain['policy']}]，重抄旧号")
    return row_dict(_get_chain(conn, chain_id))


# ---------------------------------------------------------------- 故障注入/旁读

def arm_fault(conn, kind: str, chain_id=None, note: str = "") -> dict:
    if kind not in ("读回失败", "半截回退"):
        raise ChainError(400, "故障种类只支持 读回失败/半截回退")
    cur = conn.execute(
        "INSERT INTO fault_injects(scope, chain_id, kind, armed, note, at) VALUES (?,?,?,?,?,?)",
        ("链" if chain_id else "全局", chain_id, kind, "是", note, now_iso()),
    )
    return row_dict(conn.execute("SELECT * FROM fault_injects WHERE id=?",
                                 (cur.lastrowid,)).fetchone())


def side_read(conn, media_id: int, lba: int) -> dict:
    """副卡同号旁读：全程不持主卡锁、不改任何行，前后差记〇。"""
    mapped = map_of(conn, media_id, lba)
    if mapped is None:
        raise ChainError(404, f"副卡逻辑号{lba}不在")
    block = block_at(conn, media_id, mapped["phys_no"])
    return {
        "media_id": media_id, "lba": lba, "phys_no": mapped["phys_no"],
        "generation": mapped["generation"], "align": mapped["align"],
        "payload": block["payload"] if block else "", "delta": 0,
    }


# ---------------------------------------------------------------- 同屏视图

def chain_dashboard(conn, chain_id: int) -> dict:
    """映射两行、核读、备块空闲、迁迹、读写回执同屏。"""
    chain = _get_chain(conn, chain_id)
    media_id = chain["media_id"]
    lbas = _jload(chain["lbas"], [])
    maps = [row_dict(r) for r in conn.execute(
        "SELECT lba, phys_no, generation, align FROM map_rows "
        "WHERE media_id=? AND lba IN (%s) ORDER BY lba" % ",".join("?" * len(lbas)),
        (media_id, *lbas),
    ).fetchall()]
    spares = [row_dict(r) for r in conn.execute(
        "SELECT phys_no, kind, payload FROM blocks WHERE media_id=? AND kind IN ('备用','落空','残留') ORDER BY phys_no",
        (media_id,),
    ).fetchall()]
    pages = [row_dict(r) for r in conn.execute(
        "SELECT p.round_no, p.page_no, p.kind, p.lba, p.trail_event_id, p.at, "
        "t.from_phys, t.to_phys, t.detail FROM trail_pages p "
        "LEFT JOIN trail_events t ON t.id=p.trail_event_id "
        "WHERE p.chain_id=? ORDER BY p.round_no, p.page_no",
        (chain_id,),
    ).fetchall()]
    receipts = [row_dict(r) for r in conn.execute(
        "SELECT id, round_no, kind, lba, phys_no, generation, imprint, payload, at "
        "FROM chain_receipts WHERE chain_id=? ORDER BY id", (chain_id,),
    ).fetchall()]
    verifies = [row_dict(r) for r in conn.execute(
        "SELECT kind, ref_id, projection, at FROM verify_proj WHERE media_id=? ORDER BY id",
        (media_id,),
    ).fetchall()]
    locks = conn_table_locks(conn)
    return {
        "ledger": row_dict(chain),
        "pre_snapshot": _jload(chain["pre_snapshot"], {}),
        "map_rows": maps,
        "spare_blocks": spares,
        "spare_free": spare_free_count(conn, media_id),
        "trail_pages": pages,
        "receipts": receipts,
        "verify_projections": verifies,
        "table_locks": locks,
    }


def list_chains(conn, bag: str | None = None) -> list[dict]:
    if bag:
        rows = conn.execute(
            "SELECT * FROM chain_ledgers WHERE bag=? ORDER BY id", (bag,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM chain_ledgers ORDER BY id").fetchall()
    return [row_dict(r) for r in rows]
