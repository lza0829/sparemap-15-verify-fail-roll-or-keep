"""链退回填对拍（验收红线）。

每条检查独立给结论，结构缺失类（缺迁迹页/缺核读/缺回执）先红，
绝不靠映射现状反推回退范围。两听法对称，一次只听一种。
"""
from __future__ import annotations
from app.services.chain import (
    MIGRATION_KINDS, ROLLBACK_KINDS, VALID_POLICIES, _get_chain, _jload,
    block_at, map_of, spare_free_count,
)

RED = "红"
GREEN = "绿"


def _item(code: str, verdict: str, detail: str) -> dict:
    return {"code": code, "verdict": verdict, "detail": detail}


def _pages_of(conn, chain_id: int, round_no: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM trail_pages WHERE chain_id=? AND round_no=? ORDER BY page_no",
        (chain_id, round_no),
    ).fetchall()]


def _receipts_of(conn, chain_id: int, round_no: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM chain_receipts WHERE chain_id=? AND round_no=? ORDER BY id",
        (chain_id, round_no),
    ).fetchall()]


def audit_chain(conn, chain_id: int) -> dict:
    chain = _get_chain(conn, chain_id)
    media_id = chain["media_id"]
    lbas = _jload(chain["lbas"], [])
    snap = _jload(chain["pre_snapshot"], {})
    policy = chain["policy"]
    round_no = chain["round_no"]
    items: list[dict] = []

    def red(code, detail):
        items.append(_item(code, RED, detail))

    def green(code, detail):
        items.append(_item(code, GREEN, detail))

    if policy not in VALID_POLICIES:
        red("POLICY", f"听法非法:{policy}")
        return {"chain_id": chain_id, "verdict": RED, "items": items}

    pages = _pages_of(conn, chain_id, round_no)
    page_kinds = [p["kind"] for p in pages]
    receipts = _receipts_of(conn, chain_id, round_no)
    receipt_kinds = [r["kind"] for r in receipts]

    # ---- 结构先红：迁迹页、页序、核读、回执拓印 -----------------------
    mig_pages = [k for k in page_kinds if k in MIGRATION_KINDS]
    if len(mig_pages) != len(lbas):
        red("PAGE_MIG", f"迁写页{len(mig_pages)}≠链内笔数{len(lbas)}，缺迁迹页先红")
    else:
        green("PAGE_MIG", f"迁写页齐:{mig_pages}")

    rb_pages = [p for p in pages if p["kind"] in ROLLBACK_KINDS]
    if chain["status"] == "已回退":
        if not rb_pages:
            red("PAGE_ROLLBACK", "缺迁迹回退页，不得只看映射估范围")
        else:
            green("PAGE_ROLLBACK", f"回退页:{[p['kind'] for p in rb_pages]}")
    elif chain["status"] == "读回失败":
        if "读回失败" not in page_kinds:
            red("PAGE_FAIL", "读回失败但缺失败迁迹页")
        else:
            green("PAGE_FAIL", "读回失败迁迹页在")

    # 页序里禁止冻结/挤号/半截冒充回退范围。
    fake = [k for k in page_kinds if k in ("冻结", "挤号", "半截")]
    if fake:
        red("PAGE_FAKE", f"页序出现{fake}，禁止冻结/挤号/半截冒充回退")
    else:
        green("PAGE_FAKE", "无冻结挤号半截冒充")

    # 缺读回校验先红：每笔迁写都要有核读页（通过或失败）。
    verify_pages = [p for p in pages if p["kind"] in ("核读", "读回失败")]
    if len(verify_pages) < len(mig_pages):
        red("VERIFY_MISSING", f"核读页{len(verify_pages)}<迁写页{len(mig_pages)}，缺读回校验先红")
    else:
        green("VERIFY_MISSING", "每笔迁写都有读回校验")

    # 成功迁写回执拓印必须先于读回失败回执入册。
    fail_receipt_idx = [i for i, k in enumerate(receipt_kinds) if k == "读回失败"]
    mig_receipt_idx = [i for i, k in enumerate(receipt_kinds) if k == "迁写成功"]
    if fail_receipt_idx:
        if not mig_receipt_idx or max(mig_receipt_idx) > min(fail_receipt_idx):
            red("RECEIPT_ORDER", "失败回执早于迁写回执，拓印次序红")
        else:
            green("RECEIPT_ORDER", "两笔迁写回执先入册，再出读回失败回执")
    elif chain["status"] == "读回失败":
        red("RECEIPT_FAIL", "读回失败但无失败回执拓印")

    # 映射刷新证据：每个迁写过的逻辑号都有映射投影。
    map_proj = [dict(r) for r in conn.execute(
        "SELECT * FROM verify_proj WHERE media_id=? AND kind='映射' ORDER BY id",
        (media_id,)).fetchall()]
    order = _jload(chain["step_order"], [])
    if len(map_proj) < len(order):
        red("MAP_REFRESH", f"映射投影{len(map_proj)}<已迁笔数{len(order)}，缺映射刷新先红")
    else:
        green("MAP_REFRESH", "映射刷新投影齐")

    if chain["status"] not in ("已回退", "回退失败"):
        reds = [i for i in items if i["verdict"] == RED]
        return {"chain_id": chain_id, "verdict": RED if reds else GREEN,
                "items": items, "note": "链未结案，仅结构对拍"}

    # ---- 结案后的范围红线 ------------------------------------------------
    if chain["status"] == "回退失败":
        # 半截回退失败同回：活数据必须仍是读回失败时的新号态（分毫未动）。
        for lba in lbas:
            mapped = map_of(conn, media_id, lba)
            if mapped["align"] != "对齐":
                red("HALF_STATE", f"逻{lba}回退失败后状态被破坏")
        green("HALF_STATE", "半截回退失败，事务同回，活数据未被半改")
        verdict = RED if any(i["verdict"] == RED for i in items) else GREEN
        return {"chain_id": chain_id, "verdict": verdict, "items": items}

    final_phys = _jload(chain["final_phys"], {})
    final_gens = _jload(chain["final_gens"], {})
    failed_lba = chain["failed_lba"]
    expected_scope = [failed_lba] if policy == "只退第二笔" else list(lbas)

    # 终号组合与所听范围一致性。
    for lba in lbas:
        mapped = map_of(conn, media_id, lba)
        before = snap[str(lba)]
        if policy == "只退第二笔":
            if lba == failed_lba:
                want_phys, want_gen = before["phys_no"], before["generation"]
                tag = "应回写前"
            else:
                # 第一笔保持新号可核：绝不能被第二笔回退扯回旧号。
                want_phys, want_gen = mapped["phys_no"], mapped["generation"]
                tag = "应保新号"
                if mapped["phys_no"] == before["phys_no"] and mapped["generation"] == before["generation"]:
                    red("SCOPE_12", f"只退第二笔但逻{lba}被扯回旧号，错账")
        else:
            want_phys, want_gen = before["phys_no"], before["generation"]
            tag = "整链应回写前"
        if str(lba) not in final_phys:
            red(f"FINAL_CELL_{lba}", f"链退册三格缺{lba}终号")
            continue
        if final_phys[str(lba)] != want_phys or final_gens[str(lba)] != want_gen:
            red(f"FINAL_{lba}", f"逻{lba}终号({final_phys.get(str(lba))},{final_gens.get(str(lba))})"
                                f"与{tag}({want_phys},{want_gen})矛盾")
        # 代次列与物理号列必须一起回。
        if (final_phys[str(lba)] == before["phys_no"]) != (final_gens[str(lba)] == before["generation"]):
            red(f"GEN_DANGLE_{lba}", f"逻{lba}只回物理号或只回代次，代次悬空")
    if not any(i["verdict"] == RED and i["code"].startswith(("FINAL_", "SCOPE_", "GEN_")) for i in items):
        green("SCOPE_FINAL", f"终号组合与听法[{policy}]一致")

    # 收回备块数 = 所听收回笔数；空闲差（相对失败定格水位）同值，禁止空闲乱跳。
    reclaimed = chain["reclaimed_spares"]
    if reclaimed != len(expected_scope):
        red("RECLAIM_COUNT", f"收回备块数{reclaimed}≠所听范围笔数{len(expected_scope)}")
    free_now = spare_free_count(conn, media_id)
    base_free = chain["spare_free_at_fail"]
    if base_free is None:
        base_free = chain["spare_free_before"]
    free_delta = free_now - base_free
    if free_delta != reclaimed:
        red("SPARE_DELTA", f"备块空闲差{free_delta}≠收回备块数{reclaimed}，空闲乱跳")
    else:
        green("SPARE_DELTA", f"空闲差{free_delta}=收回笔数{reclaimed}")
    # 被收回的物理块确实回到备用池。
    for p in rb_pages:
        ev = conn.execute("SELECT * FROM trail_events WHERE id=?",
                          (p["trail_event_id"],)).fetchone()
        if ev is not None:
            blk = block_at(conn, media_id, ev["from_phys"])
            if blk is None or blk["kind"] != "备用":
                red("SPARE_RETURN", f"物{ev['from_phys']}未回到备用池")
    if not any(i["code"] == "SPARE_RETURN" for i in items):
        green("SPARE_RETURN", "范围内新块全部收回备用池")

    # 迁迹回退事件种类必须能区分单笔与整链。
    kinds = {p["kind"] for p in rb_pages}
    if policy == "只退第二笔":
        if "整链回退" in kinds:
            red("EVENT_SCOPE", "听只退第二笔，迁迹却写成整链回退")
        elif "单笔回退" not in kinds:
            red("EVENT_SCOPE", "缺单笔回退行")
        else:
            green("EVENT_SCOPE", "迁迹为单笔回退，与听法一致")
    else:
        if "单笔回退" in kinds:
            red("EVENT_SCOPE", "听整链却只出现单笔回退行")
        elif "整链回退" not in kinds:
            red("EVENT_SCOPE", "缺整链回退行")
        else:
            green("EVENT_SCOPE", "迁迹为整链回退，与听法一致")

    # 核读失败投影不得把未回退号画成成功对齐。
    proj_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM verify_proj WHERE media_id=? AND kind='读回失败投影' ORDER BY id",
        (media_id,)).fetchall()]
    for lba in lbas:
        rows_lba = [r for r in proj_rows if r["ref_id"] == lba]
        if not rows_lba:
            red(f"PROJ_{lba}", f"逻{lba}缺失败投影")
            continue
        last = rows_lba[-1]["projection"]
        rolled_back = lba in expected_scope
        if not rolled_back and ("成功对齐" in last and "不宣称" not in last and "未回退" not in last):
            red(f"PROJ_{lba}", f"未回退逻{lba}被投影画成成功对齐:{last}")
    if not any(i["code"].startswith("PROJ_") and i["verdict"] == RED for i in items):
        green("PROJ_HONEST", "失败投影未粉饰未回退号")

    # 禁止把「两臂各自做完就算对」当验收：必须存在与听法匹配的回退收口页。
    if not any(p["kind"].endswith("收口") for p in pages):
        red("CLOSURE", "两臂各自做完但无回退收口，不算验收通过")
    else:
        green("CLOSURE", "回退收口在案，按听法验收而非按做完臂数")

    reds = [i for i in items if i["verdict"] == RED]
    return {"chain_id": chain_id, "verdict": RED if reds else GREEN,
            "policy": policy, "items": items}
