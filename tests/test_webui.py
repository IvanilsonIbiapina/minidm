"""Testes do webui servido pela API (`GET /` + `GET /webui/*`).

Sobe o mesmo servidor da extensão (make_handler) e confere que a UI web
(HTML/CSS/JS do WebView do APK e do navegador) é servida corretamente,
com o tipo de MIME certo e trava contra path traversal.

Rodar com:  python -m unittest discover -s tests -p "test_webui.py"
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from minidm.config import AppConfig
from minidm.scheduler import Scheduler
from minidm.server import App, make_handler, webui_dir
from minidm.store import TaskStore


class WebuiServeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="minidm-webui-")
        cfg = AppConfig(data_dir=cls.tmp)
        store = TaskStore(cls.tmp)
        cls.api = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(App(store, Scheduler(store, cfg), cfg)))
        cls.base = f"http://127.0.0.1:{cls.api.server_address[1]}"
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.api.shutdown()
        cls.api.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _get(self, path: str):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", ""), e.read()

    def _post(self, path: str, obj):
        """POST JSON → (status, dict) — mesmo formato dos testes da API."""
        req = urllib.request.Request(
            self.base + path, data=json.dumps(obj).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    # ------------------------------------------------------------------ UI
    def test_index_served(self):
        status, ctype, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b'id="list"', body)          # âncora da lista de tarefas
        self.assertIn(b"/webui/app.js", body)

    def test_index_alias(self):
        status, ctype, _ = self._get("/index.html")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)

    def test_seletor_de_qualidade_presente(self):
        """A caixa de qualidades (pós-análise, estilo IDM) existe no
        servido: diálogo no HTML, fluxo no JS e estilo no CSS."""
        _, _, html = self._get("/")
        self.assertIn(b'id="pick"', html)
        self.assertIn(b'id="pick-list"', html)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"function pickQuality", js)
        self.assertIn(b"/media/analyze", js)
        self.assertIn(b"quality_url", js)     # escolha vai direto no /add
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".sheet-back", css)

    def test_static_assets(self):
        for path, want in (("/webui/style.css", "text/css"),
                           ("/webui/app.js", "javascript")):
            status, ctype, body = self._get(path)
            self.assertEqual(status, 200, path)
            self.assertIn(want, ctype, path)
            self.assertTrue(body, path)

    def test_unknown_asset_404(self):
        status, ctype, _ = self._get("/webui/nao-existe.js")
        self.assertEqual(status, 404)
        self.assertIn("application/json", ctype)

    def test_traversal_blocked(self):
        # `..` cru e percent-encoded não pode escapar do webui/
        for path in ("/webui/../minidm/server.py",
                     "/webui/../../minidm/config.py",
                     "/webui/..%2f..%2fminidm%2fconfig.py"):
            status, _, body = self._get(path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(b"make_handler", body)   # fonte não vaza

    def test_webui_dir_exists(self):
        import os
        self.assertTrue(os.path.isdir(webui_dir()), webui_dir())

    # ------------------------------------------------------------ regressão
    def test_status_still_json(self):
        status, ctype, body = self._get("/status")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        data = json.loads(body)
        self.assertIn("tasks", data)
        self.assertIn("queue", data)

    def test_api_routes_unaffected(self):
        # rotas da extensão continuam respondendo (o webui não as engoliu)
        status, _, _ = self._get("/config")
        self.assertEqual(status, 200)

    def test_campo_de_destino(self):
        """O campo de pasta (destino padrão no placeholder, escolha do
        usuário no payload.dir) existe e o /config expõe o data_dir p/ o
        placeholder quando não há categoria."""
        _, _, html = self._get("/")
        self.assertIn(b'id="dest"', html)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"payload.dir", js)
        status, _, body = self._get("/config")
        self.assertEqual(status, 200)
        self.assertIn(b"data_dir", body)

    def test_busca_e_filtro_de_estado(self):
        """Busca + chips de estado (histórico estilo YTDLnis): input de
        busca, abas no HTML, lógica de filtro no JS e estilo."""
        _, _, html = self._get("/")
        self.assertIn(b'id="q"', html)
        self.assertIn(b'data-filter="done"', html)
        self.assertIn(b'data-filter="error"', html)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"function matchesFilter", js)
        self.assertIn(b"filterState", js)
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".filters", css)
        self.assertIn(b".tab.on", css)

    def test_interacoes_da_fila(self):
        """Menu de contexto (⋯/botão direito), propriedades, abrir
        pasta/arquivo, copiar URL e reordenar — as interações da fila
        estilo IDM estão nos três assets servidos."""
        _, _, html = self._get("/")
        # menu de contexto + diálogo de propriedades
        self.assertIn(b'id="ctx"', html)
        self.assertIn(b'data-ctx="open-folder"', html)
        self.assertIn(b'data-ctx="open-file"', html)
        self.assertIn(b'data-ctx="copy"', html)
        self.assertIn(b'data-ctx="props"', html)
        self.assertIn(b'data-ctx="up"', html)
        self.assertIn(b'data-ctx="down"', html)
        self.assertIn(b'id="props"', html)
        self.assertIn(b'id="props-list"', html)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"function openCtx", js)          # abre o menu
        self.assertIn(b'"/open"', js)                   # abrir pasta/arquivo
        self.assertIn(b"/task?id=", js)                 # propriedades
        self.assertIn(b'"/reorder"', js)                # subir/descer + DnD
        self.assertIn(b"dragstart", js)                 # arrastar p/ ordenar
        self.assertIn(b"execCommand", js)               # fallback copiar URL
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".ctx", css)
        self.assertIn(b".card.dragging", css)           # visual do arrasto
        self.assertIn(b".props-list", css)

    def test_configuracoes_e_seletor_de_pasta(self):
        """Tela de configurações (POST /config) + botões "Escolher…" do
        seletor de pastas nativo (SAF no APK, POST /browse no desktop)."""
        _, _, html = self._get("/")
        self.assertIn(b'id="cfg-btn"', html)           # ⚙ no header
        self.assertIn(b'id="cfg"', html)               # sheet
        self.assertIn(b'id="cfg-form"', html)
        self.assertIn(b'id="cf-max_concurrent"', html)
        self.assertIn(b'id="cf-throttle_bps"', html)   # exibido em KB/s
        self.assertIn(b'id="cf-proxy"', html)
        self.assertIn(b'id="cf-user_agent"', html)   # UA (igual à GUI PC)
        self.assertIn(b'id="cf-theme"', html)        # tema via config
        self.assertIn(b'id="cf-download_base"', html)
        self.assertIn(b'id="dest-pick"', html)         # Escolher… (#dest)
        self.assertIn(b'id="cfg-pick"', html)          # Escolher… (base)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"MinidmBridge", js)             # ponte do APK
        self.assertIn(b"minidmFolderPicked", js)       # callback do Java
        self.assertIn(b'"/browse"', js)                # seletor do desktop
        self.assertIn(b"function openCfg", js)
        self.assertIn(b"function cfgPayload", js)
        self.assertIn(b"throttle_bps", js)             # x1024 na saída
        self.assertIn(b'"/config"', js)
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".cfg-group", css)
        self.assertIn(b".fld", css)
        self.assertIn(b".pick-row", css)
        self.assertIn(b".sheet-acts", css)

    def test_browse_seletor_de_pasta_nativo(self):
        """POST /browse: o servidor abre o seletor nativo e devolve o
        caminho — o usuário ESCOLHE a pasta em vez de digitar."""
        with mock.patch("minidm.server._browse_dialog",
                        return_value="/Downloads/Filmes"):
            status, data = self._post("/browse", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["path"], "/Downloads/Filmes")

        # sem Tk/display: erro MENSURÁVEL (503 com causa, sem traceback)
        with mock.patch("minidm.server._browse_dialog",
                        side_effect=RuntimeError("sem display")):
            status, data = self._post("/browse", {})
        self.assertEqual(status, 503)
        self.assertIn("sem display", data["error"])

        # cancelar o diálogo devolve path vazio (o JS não preenche)
        with mock.patch("minidm.server._browse_dialog", return_value=""):
            status, data = self._post("/browse", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["path"], "")

    def test_guia_da_extensao(self):
        """Guia de primeiro uso da extensão: banner some quando a API
        vê o X-MiniDM-Ext; instalar/guia manual/check nos 3 assets."""
        _, _, html = self._get("/")
        self.assertIn(b'id="ext-guide"', html)
        self.assertIn(b'id="ext-state"', html)
        self.assertIn(b'id="ext-install"', html)
        self.assertIn(b'id="ext-guided"', html)
        self.assertIn(b'id="ext-check"', html)
        self.assertIn(b'id="ext-steps"', html)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"/ext/status", js)            # verifica conexão
        self.assertIn(b'"/ext"', js)                 # install/guided
        self.assertIn(b"minidm-ext-dismissed", js)    # dispensa persistida
        self.assertIn(b"function maybeShowExtGuide", js)
        self.assertIn(b"function checkExt", js)
        self.assertIn(b"extTick", js)                # re-verificação 10 s
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".ext-guide", css)
        self.assertIn(b".ext-steps", css)

    def test_eta_e_barra_indeterminada(self):
        """ETA na card (o /status agora manda `eta` em segundos) e barra
        "listrada" quando o total é desconhecido — antes a barra ficava
        parada em 0% o download inteiro e só "virava verde" no fim."""
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"class=\"eta\"", js)            # span na meta
        self.assertIn(b"const fmtEta", js)
        self.assertIn(b"t.eta", js)                    # lido do /status
        self.assertIn(b"indet", js)                    # classe da barra
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".bar.indet .fill", css)
        self.assertIn(b"indet-slide", css)
        self.assertIn(b".meta .eta", css)

    def test_torrent_lista_de_arquivos_e_aviso_dn(self):
        """Fidelidade torrent na webui: chip "N arquivos" (tooltip com
        os nomes), aviso quando o `dn=` do magnet promete nome que o
        torrent não entrega, e as duas coisas nas propriedades."""
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"class=\"chip files\"", js)     # chip no card
        self.assertIn(b"t.files", js)                  # lido do /status
        self.assertIn(b"t.warn", js)                   # aviso no card
        self.assertIn(b"s.files", js)                  # lista nas props
        self.assertIn(b"s.warn", js)
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".warn", css)
        self.assertIn(b"--warn: #9a6a00", css)         # contraste no claro

    def test_sheets_animam_abrir_e_fechar(self):
        """Item 7 do design: os .sheet-back (#pick/#props/#cfg) sobem
        animados e descem antes de sumir (classe .closing + animationend
        com fallback de timeout), reabertura cancela o pendente e quem
        pediu menos movimento fecha na hora."""
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"function openSheet", js)
        self.assertIn(b"function closeSheet", js)
        self.assertIn(b'classList.add("closing")', js)
        self.assertIn(b"animationend", js)
        self.assertIn(b"prefers-reduced-motion", js)
        self.assertIn(b'closeSheet($("#cfg"))', js)    # cfg roteado p/ helper
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b"@keyframes sheet-up", css)
        self.assertIn(b"@keyframes sheet-down", css)
        self.assertIn(b".sheet-back.closing", css)

    def test_sheets_prendem_o_foco(self):
        """Item 8 do design: ao abrir, o foco vai para o primeiro
        focável visível do sheet; o Tab fica preso nele (armadilha com
        wrap first↔last, o de cima = último não-hidden na ordem DOM);
        ao fechar, o foco volta para quem abriu — a guarda só salva o
        foco na abertura real (não sobrescreve durante o fechamento)."""
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"function sheetFocusables", js)
        self.assertIn(b"getClientRects", js)         # só visível é focável
        self.assertIn(b"function topSheet", js)
        self.assertIn(b'ev.key !== "Tab"', js)       # armadilha do Tab
        self.assertIn(b"sheetPrevFocus", js)         # foco de quem abriu
        self.assertIn(b"if (el.hidden) sheetPrevFocus.set", js)
        self.assertIn(b"restoreSheetFocus(el, hadFocus)", js)
        self.assertIn(b"first.focus()", js)          # foco ao abrir
        # o #pick prioriza a 1ª qualidade (Enter escolhe, não cancela)
        self.assertIn(b'box.querySelector(".pick-opt")', js)
        # os 3 sheets têm dialog acessível (index.html)
        _, _, html = self._get("/")
        for sid in (b"pick", b"props", b"cfg"):
            self.assertRegex(
                html,
                rb'id="' + sid + rb'"[^>]*>\s*<div class="sheet" role="dialog"',
            )

    def test_sheet_com_hierarquia(self):
        """Item 9 do design: hierarquia dentro do sheet — pega
        (drag-handle) no topo via .sheet::before (sumindo no modal
        centralizado), sombra própria sobre o backdrop, marcador de
        cor nas legendas dos fieldsets e ações separadas por régua.
        Os seletores .cfg-group/.fld/.pick-row/.sheet-acts são
        garantidos — não renomear."""
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b".sheet::before", css)               # drag-handle
        self.assertRegex(
            css,
            rb"\.sheet\s*\{[^}]*box-shadow",                # sombra própria
        )
        self.assertIn(b".cfg-group legend::before", css)    # marcador de cor
        self.assertRegex(
            css,
            rb"\.sheet-acts\s*\{[^}]*border-top",           # régua das ações
        )
        # modal centralizado esconde a pega (sem gesto de puxar)
        self.assertRegex(
            css,
            rb"@media \(min-width: 700px\)\s*\{[^@]*"
            rb"\.sheet::before\s*\{\s*display:\s*none",
        )
        # seletores da §2.5 continuam no CSS (contrato existente)
        for sel in (b".cfg-group", b".fld", b".pick-row", b".sheet-acts"):
            self.assertIn(sel, css)

    def test_esqueleto_do_primeiro_carregamento(self):
        """Item 10 do design: esqueleto discreto no #list até o 1º
        render OK — nasce com aria-busy="true", o render tira os .skel
        do DOM e desliga o aria-busy (flag bootDone); o #empty nasce
        escondido ("fila vazia" só é fato depois dos dados); pulso
        mínimo (só opacidade) com guarda de reduced-motion global."""
        _, _, html = self._get("/")
        # #list nasce ocupado com o esqueleto
        self.assertRegex(
            html, rb'id="list"[^>]*aria-busy="true"',
        )
        self.assertEqual(html.count(b'class="skel"'), 2)
        self.assertIn(b'aria-hidden="true"', html)      # mudo p/ leitor
        # "fila vazia" não aparece antes do primeiro poll
        self.assertRegex(html, rb'<div id="empty" class="empty" hidden>')
        # app.js: 1º render remove o esqueleto e encerra o carregamento
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b"bootDone", js)
        self.assertIn(b'list.querySelectorAll(".skel")', js)
        self.assertIn(b'setAttribute("aria-busy", "false")', js)
        # o esqueleto some do DOM, não só some visualmente
        self.assertIn(b".remove()", js)
        # pulso sutil no CSS (o bloco reduced-motion global já o mata)
        _, _, css = self._get("/webui/style.css")
        self.assertIn(b"@keyframes skel-pulse", css)
        self.assertIn(b".skel-line", css)
        self.assertRegex(css, rb"\.skel-line\s*\{[^}]*animation")

    def test_badges_e_conn_legiveis(self):
        """Item 11 do design: badge 12px com cor de texto medida por
        tema (≥4.5:1 sobre a cor mista 22% no card) e .conn 11px com
        estado textual sr-only ("conectado/offline") escrito no setConn;
        o ponto ● é mudo (aria-hidden). --warn light (#9a6a00)
        continua intocado (contrato da §2.5)."""
        _, _, css = self._get("/webui/style.css")
        self.assertRegex(css, rb"\.badge\s*\{[^}]*font-size:\s*12px")
        self.assertRegex(css, rb"\.conn\s*\{[^}]*font-size:\s*11px")
        # variáveis de texto por tema (medidas: pior par 4.53:1)
        for name, light, dark in (
            (b"--state-run", b"#1a5cc4", b"#7db3ff"),
            (b"--state-warn", b"#7a5200", b"#e0a33a"),
            (b"--state-ok", b"#0d6b3f", b"#2fbf71"),
            (b"--state-err", b"#a8241c", b"#ff8f88"),
        ):
            self.assertIn(name + b": " + light, css)   # claro
            self.assertIn(name + b": " + dark, css)    # escuro (base)
        # badges e .conn usam a cor medida, não a crua do tema
        self.assertIn(b"color: var(--state-run)", css)
        self.assertIn(b"color: var(--state-err)", css)
        self.assertRegex(css, rb"\.conn\s*\{[^}]*var\(--state-ok\)")
        self.assertIn(b".conn.off", css)
        # sr-only existe (estado do .conn p/ leitor de tela)
        self.assertIn(b".sr-only", css)
        _, _, js = self._get("/webui/app.js")
        self.assertIn(b'querySelector(".sr-only")', js)
        self.assertIn(b'"conectado"', js)
        self.assertIn(b'"offline"', js)
        # o ● vira mudo e o texto inicial nasce no markup
        _, _, html = self._get("/")
        self.assertRegex(
            html, rb'id="conn".*aria-hidden="true".*class="sr-only"',
        )
        self.assertIn(b">verificando</span>", html)
        # contrato da §2.5: --warn light continua o garantido
        self.assertIn(b"--warn: #9a6a00", css)


if __name__ == "__main__":
    unittest.main()
