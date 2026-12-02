// options.js — página de opções da extensão.
//
// Guarda em `chrome.storage.sync` (via common.js): porta da API, contador
// no ícone, notificações e o "assumir downloads" (opt-in: o background
// cancela o download do Chrome e manda o mesmo link para o minidm). O
// background lê as mesmas chaves — não há porta fixa no código.
//
// "Testar conexão" faz GET /status com X-MiniDM-Ext (a API marca a
// extensão como vista, o que também esconde o guia de 1º uso da webui).

const EXT_HDR = { "X-MiniDM-Ext": chrome.runtime.getManifest().version };

const $ = (sel) => document.querySelector(sel);

function setStatus(el, text, kind) {
  el.textContent = text;
  el.className = `status ${kind || "info"}`;
}

function fill(settings) {
  $("#apiPort").value = dmPort(settings);
  $("#badge").checked = !!settings.badge;
  $("#notifications").checked = !!settings.notifications;
  $("#takeover").checked = !!settings.takeover;
}

async function save() {
  const portEl = $("#apiPort");
  const port = parseInt(portEl.value, 10);
  if (!(port >= 1 && port <= 65535)) {
    setStatus($("#saveStatus"), "porta inválida (1 a 65535)", "error");
    portEl.focus();
    return;
  }
  const settings = {
    apiPort: port,
    badge: $("#badge").checked,
    notifications: $("#notifications").checked,
    // "assumir downloads": o background cancela o download do Chrome e
    // reenvia o mesmo link para o minidm (API offline = segue no navegador)
    takeover: $("#takeover").checked,
  };
  try {
    await chrome.storage.sync.set(settings);
    setStatus($("#saveStatus"),
              `salvo — API em 127.0.0.1:${settings.apiPort}`, "ok");
  } catch (e) {
    setStatus($("#saveStatus"), `não deu para salvar: ${e.message}`, "error");
  }
}

async function reset() {
  try {
    await chrome.storage.sync.set({ ...DM_DEFAULTS });
    fill({ ...DM_DEFAULTS });
    setStatus($("#saveStatus"), "padrões restaurados", "ok");
  } catch (e) {
    setStatus($("#saveStatus"), `não deu para salvar: ${e.message}`, "error");
  }
}

async function testConnection() {
  const btn = $("#testBtn");
  const out = $("#testStatus");
  const port = parseInt($("#apiPort").value, 10);
  if (!(port >= 1 && port <= 65535)) {
    setStatus(out, "porta inválida (1 a 65535)", "error");
    return;
  }
  btn.disabled = true;
  setStatus(out, "conectando…", "info");
  try {
    const r = await fetch(`http://127.0.0.1:${port}/status`, {
      method: "GET",
      headers: EXT_HDR,
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = await r.json();
    const n = (d && d.tasks) ? d.tasks.length : 0;
    setStatus(out, `conectado — ${n} tarefa(s) na fila`, "ok");
  } catch (e) {
    setStatus(out,
              `sem resposta em 127.0.0.1:${port} — ligue a API do navegador ` +
              "na janela do minidm (ou rode `minidm serve`)", "error");
  } finally {
    btn.disabled = false;
  }
}

async function init() {
  $("#ver").textContent = `v${chrome.runtime.getManifest().version}`;
  fill(await dmSettings());
  $("#saveBtn").addEventListener("click", save);
  $("#resetBtn").addEventListener("click", reset);
  $("#testBtn").addEventListener("click", testConnection);
  // Enter no campo da porta = testar (e não recarregar a página)
  $("#apiPort").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); testConnection(); }
  });
  // salva ao sair do campo, como nas páginas de opções do Chrome
  $("#apiPort").addEventListener("change", save);
}

init();
