// content.js — varre a página por <video>/<source> e reporta ao background.
//
// O IDM detecta o player da página e mostra o painel "Download this video".
// Aqui fazemos o equivalente: lemos as URLs de mídia já conhecidas pelo DOM
// (o webRequest pega o resto, inclusive HLS/DASH pedidos via XHR) e
// oferecemos dois atalhos de captura:
//
//   * barra flutuante "Baixar com minidm" no canto do <video> (estilo IDM);
//   * Alt+clique num link envia o link direto para o minidm.
//
// Nada aqui roda em DRM: o servidor recusa conteúdo protegido e a extensão
// só manda URL/metadados (sem chaves, sem contorno).

(function () {
  "use strict";

  function collect() {
    const out = [];
    const seen = new Set();

    function push(url, contentType, duration) {
      if (!url || seen.has(url)) return;
      if (url.startsWith("blob:") || url.startsWith("data:")) return;
      if (!/^https?:/i.test(url)) return;
      seen.add(url);
      out.push({ url, contentType: contentType || "", duration: duration || null });
    }

    for (const v of document.querySelectorAll("video")) {
      push(v.currentSrc || v.src, "", v.duration || null);
      for (const s of v.querySelectorAll("source")) {
        push(s.src, s.type || "", null);
      }
    }
    for (const a of document.querySelectorAll("audio")) {
      push(a.currentSrc || a.src, "", a.duration || null);
      for (const s of a.querySelectorAll("source")) {
        push(s.src, s.type || "", null);
      }
    }
    return out;
  }

  function report() {
    const items = collect();
    if (items.length) {
      try {
        chrome.runtime.sendMessage({ type: "media-found", items }, () => {
          // ignora erro "receiving end does not exist" quando o worker dormiu
          void chrome.runtime.lastError;
        });
      } catch (e) { /* contexto invalidado */ }
    }
  }

  report();

  // observa mudanças dinâmicas (players SPA carregam o src depois)
  const mo = new MutationObserver(() => {
    clearTimeout(mo._t);
    mo._t = setTimeout(report, 800);
  });
  mo.observe(document.documentElement, { childList: true, subtree: true });

  // quando o <video> começa a tocar, o currentSrc costuma estar completo
  document.addEventListener("play", (e) => {
    if (e.target && e.target.tagName === "VIDEO") report();
  }, true);

  // ------------------------------------------------- envio para o minidm
  function sendToMinidm(payload) {
    try {
      chrome.runtime.sendMessage({ type: "send-url", payload }, (res) => {
        void chrome.runtime.lastError;      // worker dormiu: ignora
        flash(res && res.ok ? "enviado ao minidm" : "");
      });
    } catch (e) { /* contexto invalidado */ }
  }

  // ------------------------------------------------------- Alt+clique
  // Alt+clique num link manda a URL para o minidm (como o IDM). Só http(s)
  // e nunca o próprio endereço da página. Captura na fase de captura para
  // não deixar a página abrir o link.
  document.addEventListener("click", (e) => {
    if (!e.altKey || e.button !== 0 || e.defaultPrevented) return;
    const a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
    if (!a) return;
    const url = a.href;
    if (!/^https?:/i.test(url)) return;
    if (url === location.href) return;       // âncora da própria página
    e.preventDefault();
    e.stopImmediatePropagation();
    sendToMinidm({
      url,
      referer: location.href,
      page_title: document.title || "",
    });
  }, true);

  // No Chrome o Alt+clique também é o atalho nativo de "baixar link";
  // cancelar o mousedown (antes do click) evita o download duplicado no
  // navegador. Só em links http(s) — o resto da página fica intacto.
  document.addEventListener("mousedown", (e) => {
    if (!e.altKey || e.button !== 0) return;
    const a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
    if (a && /^https?:/i.test(a.href)) e.preventDefault();
  }, true);

  // ------------------------------------- barra flutuante sobre o <video>
  const BAR_W = 190;
  let bar = null;            // host do shadow DOM (criado na 1ª vez)
  let barVideo = null;       // <video> que originou a barra
  let hideT = null;

  function flash(message) {
    if (!bar || !message) return;
    const btn = bar.shadowRoot.querySelector("button");
    btn.textContent = message;
    setTimeout(() => { btn.textContent = "⤓ Baixar com minidm"; }, 1400);
  }

  function makeBar() {
    const host = document.createElement("div");
    host.setAttribute("data-minidm-bar", "1");
    host.style.cssText = "position:fixed;z-index:2147483647;display:none;";
    const root = host.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        button {
          font: 600 13px/1 "Segoe UI", system-ui, sans-serif;
          color: #fff; background: #0a7bd8; border: 0; border-radius: 6px;
          padding: 0 12px; height: 34px; cursor: pointer;
          box-shadow: 0 2px 10px rgba(0,0,0,.35);
        }
        button:hover { background: #0866b5; }
        button:focus-visible { outline: 3px solid #fff; outline-offset: 2px; }
      </style>
      <button type="button" title="Enviar este vídeo para o minidm">
        ⤓ Baixar com minidm
      </button>`;
    root.querySelector("button").addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      sendPage(barVideo);
    });
    host.addEventListener("mouseenter", () => clearTimeout(hideT));
    host.addEventListener("mouseleave", () => hideBarSoon());
    document.documentElement.appendChild(host);
    return host;
  }

  function showBar(video) {
    if (!video || video.offsetWidth < 220 || video.offsetHeight < 120) return;
    if (!bar) bar = makeBar();
    barVideo = video;
    const r = video.getBoundingClientRect();
    // canto superior direito do vídeo, sem sair da janela
    const left = Math.max(8, Math.min(window.innerWidth - BAR_W - 8,
                                      r.right - BAR_W - 10));
    const top = Math.max(8, r.top + 10);
    bar.style.left = `${Math.round(left)}px`;
    bar.style.top = `${Math.round(top)}px`;
    bar.style.display = "block";
    clearTimeout(hideT);
  }

  function hideBarSoon() {
    clearTimeout(hideT);
    hideT = setTimeout(() => {
      if (bar) bar.style.display = "none";
      barVideo = null;
    }, 220);
  }

  // delegação: vídeos criados depois (SPA) também ganham a barra
  document.addEventListener("mouseover", (e) => {
    const v = e.target && e.target.closest ? e.target.closest("video") : null;
    if (v) { showBar(v); return; }
    if (bar && bar.style.display !== "none" && !bar.contains(e.target)) {
      hideBarSoon();
    }
  }, true);

  // rolar/redimensionar move o vídeo: esconder evita barra "solta"
  function hideNow() {
    if (bar) bar.style.display = "none";
    barVideo = null;
  }
  window.addEventListener("scroll", hideNow, { passive: true, capture: true });
  window.addEventListener("resize", hideNow, { passive: true });

  // mídia direta (mp4/m3u8/mpd servido no <video>) vai pela URL exata;
  // o resto (blob/MSE, YouTube…) é página: o minidm resolve com yt-dlp
  function sendPage(video) {
    const payload = {
      url: location.href,
      referer: location.href,
      page_title: document.title || "",
      category: "Vídeos",
    };
    const src = (video && (video.currentSrc || video.src)) || "";
    if (/^https?:/i.test(src) &&
        /\.(mp4|m4v|webm|mkv|mov|flv|ts|m3u8|mpd)(\?|$)/i.test(src)) {
      payload.url = src;
    }
    sendToMinidm(payload);
    hideBarSoon();
  }
})();
