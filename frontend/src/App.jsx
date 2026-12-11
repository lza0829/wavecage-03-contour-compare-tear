import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

async function api(path, opts) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    const t = await r.text();
    throw new Error(t || r.statusText);
  }
  return r.json();
}

function Lamp({ ok, label, gate }) {
  const cls = ok == null ? "lamp" : ok ? "lamp ok" : "lamp bad";
  const text = ok == null ? "未跑" : ok ? "过" : "红";
  return (
    <span
      className={cls}
      data-lamp={ok == null ? "未跑" : ok ? "绿" : "红"}
      data-gate={gate || undefined}
    >
      <i />
      {label ? `${label}·${text}` : text}
    </span>
  );
}

function Meter({ title, value, ok, ratio, gateKey }) {
  const cls = ["meter", ok == null ? "idle" : ok ? "ok" : "bad"].join(" ");
  const width = Math.max(0, Math.min(100, (ratio ?? (ok ? 1 : 0.15)) * 100));
  return (
    <div
      className={cls}
      data-gate={gateKey || title}
      data-ok={ok == null ? "idle" : ok ? "ok" : "bad"}
    >
      <div className="lab-row">
        <span>{title}</span>
        <Lamp ok={ok} gate={gateKey || title} />
      </div>
      <div className="val">{value ?? "—"}</div>
      <div className="bar">
        <i style={{ width: `${width}%` }} />
      </div>
    </div>
  );
}

/** 灯色词（绿/红/未跑）转回 Lamp 的三态布尔。 */
function wordOk(word) {
  if (word === "绿") return true;
  if (word === "红") return false;
  return null;
}

/** 抽样格可见数值：8 位有效数字，避免四舍五入把小误差抹掉。 */
function formatCell(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  if (Math.abs(n) !== 0 && (Math.abs(n) >= 1e6 || Math.abs(n) < 1e-4)) {
    return n.toExponential(3);
  }
  return n.toPrecision(8).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
}

/**
 * 轮廓几何：x 严格按采样点的真实网格序号 序号/(格点数-1) 映射，
 * 与后端位移表下标一一对应；返回路径与顶点（顶点供调试钩子）。
 */
function waveGeometry(samples, gridCount) {
  if (!samples?.length) return { path: "", dots: [] };
  let max = 1e-9;
  for (const s of samples) max = Math.max(max, Math.abs(Number(s.位移) || 0));
  const lastIdx = Number(samples[samples.length - 1].序号) || 0;
  const denom = Math.max(1, (Number(gridCount) || lastIdx + 1) - 1);
  const w = 640;
  const h = 140;
  const mid = h / 2;
  const dots = samples.map((s) => {
    const x = (Number(s.序号) / denom) * w;
    const y = mid - ((Number(s.位移) || 0) / max) * (h * 0.42);
    return { x, y, s };
  });
  const path = dots
    .map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`)
    .join(" ");
  return { path, dots };
}

export default function App() {
  const [status, setStatus] = useState(null);
  const [catalog, setCatalog] = useState({ 工况: [], 演练: [] });
  const [caseId, setCaseId] = useState("sine_safe");
  const [drillId, setDrillId] = useState("drill_stable");
  // 当前选中工况的同轮快照：{ 最近求解, 最近安检, 门闩, 灯色 }
  const [view, setView] = useState(null);
  const [exportText, setExportText] = useState("");
  const [exportMeta, setExportMeta] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [drillResult, setDrillResult] = useState(null);
  const caseIdRef = useRef(caseId);
  caseIdRef.current = caseId;

  const solve = view?.最近求解 || null;
  const asan = view?.最近安检 || null;
  const gates = view?.门闩 || null;
  const lights = view?.灯色 || null;
  const samples = solve?.位移抽样 || [];
  const geo = useMemo(() => waveGeometry(samples, solve?.格点数), [samples, solve?.格点数]);

  const currentCase = useMemo(
    () => (catalog.工况 || []).find((c) => c.编号 === caseId),
    [catalog, caseId],
  );

  /** 拉取某工况的同轮快照 + 该工况摘要（模态切换的核心：各看各的轮次）。 */
  const loadCase = useCallback(async (cid) => {
    const q = encodeURIComponent(cid);
    const [round, ex] = await Promise.all([
      api(`/api/round?编号=${q}`),
      api(`/api/export?编号=${q}`),
    ]);
    // 快速连续切换时，只接受最后一次选中工况的响应，防止旧轮次回灌。
    if (caseIdRef.current === cid) {
      setView(round);
      setExportText(ex.文本 || "");
      setExportMeta({ 编号: ex.编号, 灯色: ex.灯色 });
    }
    return { round, ex };
  }, []);

  const refreshStatus = useCallback(async () => {
    const st = await api("/api/status");
    setStatus(st);
    return st;
  }, []);

  useEffect(() => {
    (async () => {
      setErr("");
      try {
        const [st, cat] = await Promise.all([api("/api/status"), api("/api/catalog")]);
        setStatus(st);
        setCatalog(cat);
        const cid = st.当前工况 || "sine_safe";
        setCaseId(cid);
        caseIdRef.current = cid;
        await loadCase(cid);
      } catch (e) {
        setErr(String(e.message || e));
      }
    })();
  }, [loadCase]);

  const selectCase = useCallback(
    async (cid) => {
      setCaseId(cid);
      caseIdRef.current = cid;
      setErr("");
      try {
        // 通知后端切换锚点（/api/last、无参 /api/export 随之跟随），
        // 同时拉取该工况自己的同轮快照与摘要；两者任一失败都不让界面停在旧轮。
        await Promise.all([
          api("/api/select", { method: "POST", body: JSON.stringify({ 编号: cid }) }).catch(
            () => null,
          ),
          loadCase(cid),
        ]);
      } catch (e) {
        setErr(String(e.message || e));
      }
    },
    [loadCase],
  );

  const runSolve = async () => {
    setBusy(true);
    setErr("");
    const cid = caseIdRef.current;
    try {
      await api("/api/solve", { method: "POST", body: JSON.stringify({ 编号: cid }) });
      // 求解响应后以服务端轮次为准重新拉取快照、摘要与班次。
      await Promise.all([loadCase(cid), refreshStatus()]);
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const runAsan = async () => {
    setBusy(true);
    setErr("");
    const cid = caseIdRef.current;
    try {
      await api("/api/asan", { method: "POST", body: JSON.stringify({ 编号: cid }) });
      await Promise.all([loadCase(cid), refreshStatus()]);
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const runDrill = async () => {
    setBusy(true);
    setErr("");
    const cid = caseIdRef.current;
    try {
      const r = await api("/api/drill", {
        method: "POST",
        body: JSON.stringify({ 编号: drillId }),
      });
      // 演练面板展示演练自身结果；主弦床/闸列/摘要仍停留在当前选中模态，
      // 旁侧演练（可能跑的是别的工况）不得顶替主轮次。
      setDrillResult(r);
      await Promise.all([loadCase(cid), refreshStatus()]);
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const reread = async () => {
    setBusy(true);
    setErr("");
    try {
      await Promise.all([refreshStatus(), loadCase(caseIdRef.current)]);
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const writeExport = async () => {
    setBusy(true);
    setErr("");
    const cid = caseIdRef.current;
    try {
      const ex = await api(`/api/export?编号=${encodeURIComponent(cid)}`);
      setExportText(ex.文本 || "");
      setExportMeta({ 编号: ex.编号, 灯色: ex.灯色 });
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const g = gates || {};
  const cflRatio = solve?.稳定比 != null ? Math.min(1, Number(solve.稳定比) / 1.2) : 0;
  const driftRatio =
    solve?.能量漂移 != null ? Math.min(1, 1 - Math.min(1, Number(solve.能量漂移) * 8)) : 0;
  const errRatio =
    solve?.最大对照误差 != null
      ? Math.min(1, 1 - Math.min(1, Number(solve.最大对照误差) * 40))
      : 0;
  const caseLampOf = (cid) => status?.轮次?.[cid]?.灯色?.对照灯;

  return (
    <div className="lab">
      <aside className="rail">
        <div className="rail-brand">
          <strong>弦笼</strong>
          <em>波动求解实验台</em>
        </div>

        <h3>弦册</h3>
        <ul className="case-list">
          {(catalog.工况 || []).map((c) => {
            const cl = caseLampOf(c.编号);
            return (
              <li key={c.编号}>
                <button
                  type="button"
                  className={caseId === c.编号 ? "on" : ""}
                  data-case-id={c.编号}
                  aria-pressed={caseId === c.编号}
                  onClick={() => selectCase(c.编号)}
                >
                  <span className="t">
                    <i
                      className={`case-dot ${cl === "绿" ? "ok" : cl === "红" ? "bad" : "idle"}`}
                      data-case-lamp={cl || "未跑"}
                    />
                    {c.标题}
                  </span>
                  <span className="s">
                    {c.边界} · {c.说明}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>

        <div className="rail-actions">
          <button type="button" className="primary" disabled={busy} onClick={runSolve}>
            推进求解
          </button>
          <button type="button" className="ghost" disabled={busy} onClick={runAsan}>
            净化安检
          </button>
          <button type="button" className="ghost" disabled={busy} onClick={reread}>
            重读弦况
          </button>
        </div>

        <div className="rail-meta" data-role="shift-counts">
          求解 {status?.求解次数 ?? 0} · 安检 {status?.安检次数 ?? 0} · 演练{" "}
          {status?.演练次数 ?? 0}
          <br />
          普通二进制 {status?.普通二进制就绪 ? "就绪" : "缺"} · 净化二进制{" "}
          {status?.净化二进制就绪 ? "就绪" : "缺"}
        </div>
      </aside>

      <main className="bench" data-case-id={caseId} data-compare={solve ? (solve.对照通过 ? "green" : "red") : "idle"}>
        <div className="bench-head">
          <div>
            <h2 data-role="bench-title">{currentCase?.标题 || "未选工况"}</h2>
            <p>{currentCase?.说明 || "从左侧弦册点选一条弦。"}</p>
          </div>
          <div className="bench-actions">
            <button
              type="button"
              className="ghost"
              disabled={busy}
              data-role="export-button"
              onClick={writeExport}
            >
              写出弦况摘要
            </button>
          </div>
        </div>

        {err ? <div className="err" role="alert">{err}</div> : null}

        <div className="string-stage" data-case-id={caseId}>
          <div className="cap">
            <span>弦床 · 位移轮廓</span>
            <span data-role="bed-meta">
              {solve
                ? `${solve.工况编号} · 抽样 ${samples.length}/${solve.格点数}`
                : "尚未推进"}
            </span>
          </div>
          <svg className="wave-svg" viewBox="0 0 640 140" preserveAspectRatio="none" data-role="wave-svg">
            <line className="axis" x1="0" y1="70" x2="640" y2="70" />
            {geo.path ? (
              <path d={geo.path} data-role="wave-path" data-points={samples.length} />
            ) : null}
          </svg>
        </div>

        {samples.length ? (
          <div className="sample-strip" data-role="sample-grid" data-case-id={caseId}>
            {samples.map((s) => (
              <div
                className="sample-cell"
                key={s.序号}
                data-case-id={caseId}
                data-idx={s.序号}
                data-value={s.位移}
              >
                <span className="idx">#{s.序号}</span>
                <b title={`接口位移=${s.位移}`}>{formatCell(s.位移)}</b>
              </div>
            ))}
          </div>
        ) : (
          <div className="note">弦床空闲。选定工况后点「推进求解」，轮廓与抽样会落在这里。</div>
        )}

        <div className="note" data-role="bench-summary">
          {solve?.摘要 || status?.说明 || ""}
        </div>
      </main>

      <aside className="gates" data-case-id={caseId} data-role="gate-column">
        <h3>闸列</h3>
        <div className="gate-case" data-role="gate-case" data-case-id={caseId}>
          <span>{currentCase?.标题 || "未选工况"}</span>
          <Lamp
            ok={solve ? !!solve.总通过 : null}
            label="本轮总闸"
            gate="总通过"
          />
        </div>
        <Meter
          title="稳定比"
          gateKey="稳定比"
          value={solve?.稳定比 != null ? Number(solve.稳定比).toFixed(4) : null}
          ok={g.稳定比 ? g.稳定比.通过 : solve ? !!solve.稳定比通过 : null}
          ratio={solve ? (solve.稳定比通过 ? 0.85 : cflRatio) : 0}
        />
        <Meter
          title="能量漂移"
          gateKey="能量漂移"
          value={solve?.能量漂移 != null ? Number(solve.能量漂移).toFixed(5) : null}
          ok={g.能量漂移 ? g.能量漂移.通过 : solve ? !!solve.能量通过 : null}
          ratio={solve ? (solve.能量通过 ? Math.max(0.35, driftRatio) : 0.2) : 0}
        />
        <Meter
          title="对照误差"
          gateKey="对照误差"
          value={solve?.最大对照误差 != null ? Number(solve.最大对照误差).toFixed(6) : null}
          ok={g.对照误差 ? g.对照误差.通过 : solve ? !!solve.对照通过 : null}
          ratio={solve ? (solve.对照通过 ? Math.max(0.4, errRatio) : 0.18) : 0}
        />
        <Meter
          title="内存安检"
          gateKey="内存安检"
          value={asan ? (asan.安检净 ? "净" : "红") : null}
          ok={g.内存安检 ? g.内存安检.通过 : asan ? !!asan.安检净 : null}
          ratio={asan ? (asan.安检净 ? 1 : 0.25) : 0}
        />
        <Meter
          title="求解耗时"
          gateKey="求解耗时"
          value={
            solve?.耗时毫秒 != null ? `${Number(solve.耗时毫秒).toFixed(1)} ms` : null
          }
          ok={g.求解耗时 ? g.求解耗时.通过 : solve ? !!solve.耗时通过 : null}
          ratio={solve ? 0.7 : 0}
        />
        <div className="note gate-note" data-role="asan-note">
          {asan?.安检说明 || "安检未跑。闸列与弦床同轮对照。"}
        </div>
      </aside>

      <footer className="foot">
        <section>
          <h3>演练条</h3>
          <div className="drill-row">
            <select
              value={drillId}
              onChange={(e) => setDrillId(e.target.value)}
              data-role="drill-select"
            >
              {(catalog.演练 || []).map((d) => (
                <option key={d.编号} value={d.编号}>
                  {d.标题}
                </option>
              ))}
            </select>
            <div className="foot-actions">
              <button
                type="button"
                className="primary"
                disabled={busy}
                data-role="drill-button"
                onClick={runDrill}
              >
                跑演练
              </button>
            </div>
          </div>
          <p className="note" style={{ margin: 0 }}>
            {(catalog.演练 || []).find((d) => d.编号 === drillId)?.说明 || ""}
          </p>
          {drillResult ? (
            <div data-role="drill-result" data-drill={drillResult.演练?.编号} data-pass={drillResult.演练通过 ? "true" : "false"}>
              <p className="note drill-verdict" style={{ marginTop: "0.5rem" }}>
                「{drillResult.演练?.标题}」（{drillResult.同轮灯色?.工况标题 || drillResult.求解?.工况标题}）
                {drillResult.演练通过 ? "通过" : "未过"}
              </p>
              {drillResult.同轮灯色 ? (
                <p className="drill-lights" data-role="drill-lights">
                  同轮灯色：对照{drillResult.同轮灯色.对照灯} · 稳定
                  {drillResult.同轮灯色.稳定比灯} · 能量{drillResult.同轮灯色.能量灯} ·
                  安检{drillResult.同轮灯色.安检灯}
                </p>
              ) : null}
              <ul className="checks" data-role="drill-checks">
                {(drillResult.核对 || []).map((k) => (
                  <li
                    key={k.项}
                    className={k.通过 ? "ok" : "bad"}
                    data-check={k.项}
                    data-pass={k.通过 ? "true" : "false"}
                    title={k.实际 == null ? "" : String(k.实际)}
                  >
                    {k.项}:{k.通过 ? "过" : "红"}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
        <section>
          <h3>弦况摘要</h3>
          <div
            className="export-lamps"
            data-role="export-lamps"
            data-case-id={exportMeta?.编号 || caseId}
          >
            <Lamp ok={wordOk(exportMeta?.灯色?.轮廓灯)} label="轮廓" gate="摘要轮廓" />
            <Lamp ok={wordOk(exportMeta?.灯色?.对照灯)} label="对照" gate="摘要对照" />
            <Lamp ok={wordOk(exportMeta?.灯色?.稳定比灯)} label="稳定" gate="摘要稳定" />
            <Lamp ok={wordOk(exportMeta?.灯色?.能量灯)} label="能量" gate="摘要能量" />
            <Lamp ok={wordOk(exportMeta?.灯色?.安检灯)} label="安检" gate="摘要安检" />
          </div>
          <pre data-role="export-text" data-export-case={exportMeta?.编号 || caseId}>
            {exportText || "摘要空。求解或写出后显示纯文本行。"}
          </pre>
        </section>
      </footer>
    </div>
  );
}
