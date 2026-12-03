import React, { useEffect, useMemo, useState } from "react";
import { api } from "../api";

const POLICIES = ["只退第二笔", "整链"];
const BAGS = ["链退册15", "单迁15甲"];

export default function ChainBack() {
  const [media, setMedia] = useState([]);
  const [mediaId, setMediaId] = useState("");
  const [lbasText, setLbasText] = useState("12,13");
  const [policy, setPolicy] = useState(POLICIES[0]);
  const [bag, setBag] = useState(BAGS[0]);
  const [chains, setChains] = useState([]);
  const [cid, setCid] = useState(null);
  const [dash, setDash] = useState(null);
  const [audit, setAudit] = useState(null);
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");

  useEffect(() => {
    api("/介质")
      .then((rows) => {
        setMedia(rows);
        const active = rows.find((m) => m.active === "是") || rows[0];
        if (active) setMediaId(active.id);
      })
      .catch((e) => setErr(e.message));
    loadChains();
  }, []);

  const loadChains = () =>
    api("/链退/册")
      .then(setChains)
      .catch((e) => setErr(e.message));

  const refresh = (id) => {
    const target = id || cid;
    if (!target) return;
    api(`/链退/同屏/${target}`).then(setDash).catch((e) => setErr(e.message));
    api(`/链退/对拍/${target}`).then(setAudit).catch((e) => setErr(e.message));
  };

  useEffect(() => {
    if (cid) refresh(cid);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cid]);

  const call = async (path, body) => {
    setErr("");
    setNote("");
    try {
      const r = await api(path, { method: "POST", body: JSON.stringify(body) });
      setNote(r.aborted ? r.reason : "已执行");
      await loadChains();
      refresh(body.chain_id);
      return r;
    } catch (e) {
      setErr(e.message);
      return null;
    }
  };

  const lbas = useMemo(
    () => lbasText.split(",").map((s) => Number(s.trim())).filter((n) => Number.isInteger(n)),
    [lbasText]
  );

  const openChain = async () => {
    setErr("");
    try {
      const r = await api("/链退/开链", {
        method: "POST",
        body: JSON.stringify({ media_id: Number(mediaId), lbas, policy, bag }),
      });
      setCid(r.id);
      setNote(`已开链 #${r.id}，听法 ${r.policy}`);
      await loadChains();
      refresh(r.id);
    } catch (e) {
      setErr(e.message);
    }
  };

  const ledger = dash?.ledger;
  const auditColor = audit?.verdict === "绿" ? "var(--good)" : "var(--bad)";

  return (
    <section className="sheet">
      <h2>链退册15 · 两听法回退</h2>

      <div className="form-line">
        <select value={mediaId} onChange={(e) => setMediaId(e.target.value)}>
          {media.map((m) => (
            <option key={m.id} value={m.id}>{m.name}</option>
          ))}
        </select>
        <input value={lbasText} onChange={(e) => setLbasText(e.target.value)} style={{ width: 90 }} />
        <select value={policy} onChange={(e) => setPolicy(e.target.value)}>
          {POLICIES.map((p) => <option key={p}>{p}</option>)}
        </select>
        <select value={bag} onChange={(e) => setBag(e.target.value)}>
          {BAGS.map((b) => <option key={b}>{b}</option>)}
        </select>
        <button onClick={openChain}>开链抄旧号</button>
      </div>

      <div className="form-line">
        <select value={cid ?? ""} onChange={(e) => setCid(Number(e.target.value))}>
          <option value="" disabled>选链</option>
          {chains.map((c) => (
            <option key={c.id} value={c.id}>
              #{c.id} {c.bag} 听[{c.policy}] 轮{c.round_no} {c.status}
            </option>
          ))}
        </select>
        {lbas[0] !== undefined && (
          <>
            <button className="ghost" onClick={() => call("/链退/迁写", { chain_id: cid, lba: lbas[0] })}>迁第一笔</button>
            <button className="ghost" onClick={() => call("/链退/读回", { chain_id: cid, lba: lbas[0] })}>第一笔读回</button>
            {lbas[1] !== undefined && (
              <>
                <button className="ghost" onClick={() => call("/链退/迁写", { chain_id: cid, lba: lbas[1] })}>迁第二笔</button>
                <button onClick={() => call("/链退/读回", { chain_id: cid, lba: lbas[1], inject_fail: true })}>制造第二笔读回失败</button>
              </>
            )}
            <button className="ghost" onClick={() => call("/链退/故障", { chain_id: cid, kind: "半截回退" })}>布半截故障</button>
            <button onClick={() => call("/链退/回退", { chain_id: cid })}>按听法回退</button>
            <button className="ghost" onClick={() => call("/链退/二轮", { chain_id: cid })}>开第二轮（不翻听）</button>
            <button className="ghost" onClick={() => refresh()}>刷新同屏</button>
          </>
        )}
      </div>

      {err && <p className="err">{err}</p>}
      {note && <p className="tag" style={{ display: "inline-block" }}>{note}</p>}

      {audit && (
        <div className="card" style={{ maxWidth: "none", margin: "10px 0", borderColor: auditColor }}>
          <b style={{ color: auditColor }}>对拍结论：{audit.verdict}</b>
          <span className="tag">听法 {audit.policy || ledger?.policy}</span>
          <table style={{ marginTop: 8 }}>
            <tbody>
              {audit.items.map((i) => (
                <tr key={i.code}>
                  <td style={{ color: i.verdict === "绿" ? "var(--good)" : "var(--bad)", width: 60 }}>{i.verdict}</td>
                  <td style={{ width: 160 }}>{i.code}</td>
                  <td>{i.detail}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {dash && (
        <>
          <div className="form-line" style={{ marginTop: 14 }}>
            <span className="tag">链 #{ledger.id} · {ledger.bag} · 听[{ledger.policy}]</span>
            <span className="tag">状态 {ledger.status}</span>
            <span className="tag">轮次 {ledger.round_no}</span>
            <span className="tag">开链前空闲 {ledger.spare_free_before}</span>
            <span className="tag">失败时空闲 {ledger.spare_free_at_fail ?? "—"}</span>
            <span className="tag">当前空闲 {dash.spare_free}</span>
            <span className="tag">收回备块数 {ledger.reclaimed_spares}</span>
            {dash.table_locks?.length > 0 && <span className="tag" style={{ color: "var(--bad)" }}>表锁持有中</span>}
          </div>

          <h3>映射两行（物理号 · 代次 · 对齐）</h3>
          <table>
            <thead><tr><th>逻辑号</th><th>物理号</th><th>代次</th><th>对齐</th><th>写前旧号/代次</th></tr></thead>
            <tbody>
              {dash.map_rows.map((r) => {
                const pre = dash.pre_snapshot[String(r.lba)];
                return (
                  <tr key={r.lba}>
                    <td>{r.lba}</td><td>{r.phys_no}</td><td>{r.generation}</td><td>{r.align}</td>
                    <td>{pre ? `${pre.phys_no} / ${pre.generation}` : "—"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>

          <h3>链退册三格（终号与收回）</h3>
          <table>
            <thead><tr><th>12终号</th><th>13终号</th><th>收回备块数</th></tr></thead>
            <tbody>
              <tr>
                <td>{ledger.final_phys ? JSON.parse(ledger.final_phys)["12"] ?? "—" : "—"}</td>
                <td>{ledger.final_phys ? JSON.parse(ledger.final_phys)["13"] ?? "—" : "—"}</td>
                <td>{ledger.reclaimed_spares}</td>
              </tr>
            </tbody>
          </table>

          <h3>备块 / 残留 / 落空</h3>
          <table>
            <thead><tr><th>物理号</th><th>状态</th><th>载荷</th></tr></thead>
            <tbody>
              {dash.spare_blocks.map((b) => (
                <tr key={b.phys_no}><td>{b.phys_no}</td><td>{b.kind}</td><td>{b.payload || "空"}</td></tr>
              ))}
            </tbody>
          </table>

          <h3>迁迹页序（两笔迁写 · 读回失败 · 回退 · 核读，冻结挤号不得插入）</h3>
          <table>
            <thead><tr><th>轮</th><th>页</th><th>种类</th><th>逻辑号</th><th>从</th><th>到</th><th>说明</th></tr></thead>
            <tbody>
              {dash.trail_pages.map((p) => (
                <tr key={`${p.round_no}-${p.page_no}`}>
                  <td>{p.round_no}</td><td>{p.page_no}</td><td>{p.kind}</td>
                  <td>{p.lba ?? ""}</td><td>{p.from_phys ?? ""}</td><td>{p.to_phys ?? ""}</td>
                  <td>{p.detail || ""}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3>读写回执拓印（迁写成功先入册，失败回执同窗可核）</h3>
          <table>
            <thead><tr><th>ID</th><th>轮</th><th>种类</th><th>逻辑号</th><th>物理号</th><th>代次</th><th>拓印</th></tr></thead>
            <tbody>
              {dash.receipts.map((r) => (
                <tr key={r.id}>
                  <td>{r.id}</td><td>{r.round_no}</td><td>{r.kind}</td>
                  <td>{r.lba ?? ""}</td><td>{r.phys_no ?? ""}</td><td>{r.generation ?? ""}</td>
                  <td>{r.imprint}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3>核读投影（失败投影不粉饰未回退号）</h3>
          <table>
            <thead><tr><th>种类</th><th>引用</th><th>投影</th><th>时间</th></tr></thead>
            <tbody>
              {dash.verify_projections.map((p, i) => (
                <tr key={i}>
                  <td>{p.kind}</td><td>{p.ref_id ?? ""}</td><td>{p.projection}</td><td>{p.at}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
