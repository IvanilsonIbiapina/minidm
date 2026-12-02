// common.js — preferências compartilhadas (background, popup e opções).
//
// O Chrome MV3 não deixa o popup importar o service worker, então este
// arquivo é carregado dos dois jeitos:
//   * background.js: `importScripts("common.js")` no topo;
//   * popup.html / options.html: `<script src="common.js">` antes do seu.
//
// As preferências ficam em `chrome.storage.sync` (acompanham a conta do
// navegador). A leitura é cacheada em memória: o webRequest dispara muito
// e não pode esperar o storage a cada requisição; `storage.onChanged`
// invalida o cache quando a página de opções salva.

const DM_DEFAULTS = Object.freeze({
  apiPort: 9742,         // porta da API local (config `api_port` do minidm)
  notifications: true,   // aviso do sistema ao enfileirar um download
  badge: true,           // contador de mídias no ícone (por aba)
  takeover: false,       // assumir downloads do navegador (em breve)
});

let _dmSettings = null;

async function dmSettings() {
  if (_dmSettings) return _dmSettings;
  try {
    _dmSettings = {
      ...DM_DEFAULTS,
      ...(await chrome.storage.sync.get(DM_DEFAULTS)),
    };
  } catch (e) {
    _dmSettings = { ...DM_DEFAULTS };     // storage indisponível: padrões
  }
  return _dmSettings;
}

// porta válida (1..65535); qualquer valor estranho cai no padrão
function dmPort(settings) {
  const n = parseInt(settings && settings.apiPort, 10);
  return n >= 1 && n <= 65535 ? n : DM_DEFAULTS.apiPort;
}

// base da API — TODO acesso ao minidm passa por aqui (nada fixo no código)
async function dmApiBase() {
  return `http://127.0.0.1:${dmPort(await dmSettings())}`;
}

try {
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "sync") _dmSettings = null;
  });
} catch (e) { /* contexto sem storage (testes/estático) */ }
