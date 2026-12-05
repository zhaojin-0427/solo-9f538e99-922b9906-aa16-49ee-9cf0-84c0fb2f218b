// 事务演练页 + 回看页“开演练”弹窗交互
async function drillPost(url, body) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    throw new Error(data.error || "请求失败");
  }
  return data.result;
}

function drillMsg(id, text, ok) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = "msg " + (ok ? "ok" : "err");
}

function renderQuery(el, q) {
  if (!q) return;
  let html = '<table class="data"><thead><tr>';
  for (const c of q.columns) html += `<th>${c}</th>`;
  html += "</tr></thead><tbody>";
  for (const row of q.rows) {
    html += "<tr>" + row.map((v) => `<td>${v === null ? "" : v}</td>`).join("") + "</tr>";
  }
  html += "</tbody></table>";
  html += `<p class="muted small">共 ${q.row_count} 行${q.truncated ? "（超限截断）" : ""}</p>`;
  el.innerHTML = html;
  el.classList.remove("hidden");
}

// ---- 回看页：开演练弹窗 ----
let drillOrigin = null;
function openDrill(branchId, seq) {
  drillOrigin = { branchId, seq };
  const modal = document.getElementById("drill-modal");
  const nameEl = document.getElementById("drill-name");
  if (nameEl) nameEl.value = "";
  modal.classList.remove("hidden");
}
function closeDrill() {
  document.getElementById("drill-modal").classList.add("hidden");
}
const btnCreateDrill = document.getElementById("btn-create-drill");
if (btnCreateDrill) {
  btnCreateDrill.addEventListener("click", async () => {
    const name = document.getElementById("drill-name").value;
    try {
      const r = await drillPost(
        `/api/branches/${drillOrigin.branchId}/drills/${drillOrigin.seq}`,
        { name });
      toast("练习库已创建，进入事务演练");
      window.location.href = `/drills/${r.drill_id}`;
    } catch (e) {
      toast(e.message, false);
    }
  });
}

// ---- 演练工作台 ----
const DRILL_ID = window.DRILL_ID;
if (DRILL_ID) {
  const bind = (id, fn) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("click", fn);
  };
  const refresh = () => window.location.reload();

  bind("btn-resume", async () => {
    try {
      await drillPost(`/api/drills/${DRILL_ID}/resume`);
      toast("已恢复演练进度");
      refresh();
    } catch (e) { toast(e.message, false); }
  });
  bind("btn-restart", async () => {
    if (!confirm("从原节点重开会丢弃练习库当前状态，确定继续？")) return;
    try {
      await drillPost(`/api/drills/${DRILL_ID}/restart`);
      toast("已从原节点重开练习库");
      refresh();
    } catch (e) { toast(e.message, false); }
  });
  bind("btn-finish", async () => {
    if (!confirm("结束后练习库将被删除（操作记录保留），确定结束？")) return;
    try {
      await drillPost(`/api/drills/${DRILL_ID}/finish`);
      toast("演练已结束，练习库已释放");
      refresh();
    } catch (e) { toast(e.message, false); }
  });

  bind("btn-a-begin", async () => {
    try {
      await drillPost(`/api/drills/${DRILL_ID}/a/begin`);
      drillMsg("a-msg", "写事务已开启（BEGIN IMMEDIATE）", true);
      setTimeout(refresh, 600);
    } catch (e) { drillMsg("a-msg", e.message, false); }
  });
  bind("btn-a-commit", async () => {
    try {
      await drillPost(`/api/drills/${DRILL_ID}/a/commit`);
      drillMsg("a-msg", "已提交 COMMIT", true);
      setTimeout(refresh, 600);
    } catch (e) { drillMsg("a-msg", e.message, false); }
  });
  bind("btn-a-rollback", async () => {
    try {
      await drillPost(`/api/drills/${DRILL_ID}/a/rollback`);
      drillMsg("a-msg", "已回滚 ROLLBACK", true);
      setTimeout(refresh, 600);
    } catch (e) { drillMsg("a-msg", e.message, false); }
  });
  bind("btn-a-exec", async () => {
    const sql = document.getElementById("a-sql").value;
    try {
      const r = await drillPost(`/api/drills/${DRILL_ID}/a/execute`, { sql });
      drillMsg("a-msg", `语句成功，影响 ${r.changes} 行（事务仍未提交）`, true);
      setTimeout(refresh, 700);
    } catch (e) {
      drillMsg("a-msg", e.message, false);
      toast(e.message, false);
    }
  });

  bind("btn-b-begin", async () => {
    try {
      await drillPost(`/api/drills/${DRILL_ID}/b/begin-read`);
      drillMsg("b-msg", "读事务已开启，首次查询将取得快照", true);
      setTimeout(refresh, 600);
    } catch (e) { drillMsg("b-msg", e.message, false); }
  });
  bind("btn-b-end", async () => {
    try {
      await drillPost(`/api/drills/${DRILL_ID}/b/end-read`);
      drillMsg("b-msg", "读事务已结束", true);
      setTimeout(refresh, 600);
    } catch (e) { drillMsg("b-msg", e.message, false); }
  });
  bind("btn-b-query", async () => {
    const sql = document.getElementById("b-sql").value;
    try {
      const q = await drillPost(`/api/drills/${DRILL_ID}/b/query`, { sql });
      drillMsg("b-msg", `查询返回 ${q.row_count} 行`, true);
      renderQuery(document.getElementById("b-result"), q);
      setTimeout(refresh, 900);
    } catch (e) {
      drillMsg("b-msg", e.message, false);
      toast(e.message, false);
    }
  });
  bind("btn-b-roster", async () => {
    try {
      const q = await drillPost(`/api/drills/${DRILL_ID}/b/roster`);
      drillMsg("b-msg", `选课名单 ${q.row_count} 行`, true);
      renderQuery(document.getElementById("b-result"), q);
      setTimeout(refresh, 900);
    } catch (e) {
      drillMsg("b-msg", e.message, false);
      toast(e.message, false);
    }
  });
}
