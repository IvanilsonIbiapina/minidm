"""Captura estilo IDM (Frente B): assumir downloads, Alt+clique e barra no player.

Três caminhos, todos da extensão (`browser_ext/`):

1. **takeover** (opt-in, `takeover` em `chrome.storage.sync`): quando o
   Chrome começa um download http(s), o background cancela e manda o
   MESMO link para o minidm (referer/cookies). Se a API não responde, o
   download segue no navegador — nunca se perde o arquivo. "Salvar página"
   (text/html) e downloads criados pela própria extensão ficam de fora.
2. **Alt+clique** num link: envia a URL para o minidm sem abrir o link.
3. **barra flutuante** "Baixar com minidm" no canto do `<video>`
   (shadow DOM, `MutationObserver` p/ players SPA): mídia direta vai pela
   URL exata; blob/MSE (YouTube…) vai como página e o yt-dlp resolve.

Lê os arquivos como bytes (não executa JS); o servidor é coberto pelos
testes de API.

Rodar com:  python -m unittest discover -s tests -p "test_ext_capture.py"
"""

from __future__ import annotations

import json
import os
import unittest

from minidm.extsetup import default_ext_dir


def _read(name: str) -> bytes:
    with open(os.path.join(default_ext_dir(), name), "rb") as f:
        return f.read()


class ManifestDownloadsTest(unittest.TestCase):
    def test_permissao_de_downloads(self):
        mf = json.loads(_read("manifest.json").decode("utf-8"))
        self.assertIn("downloads", mf.get("permissions", []))
        # cookies p/ CDN que exige sessão (o IDM também manda)
        self.assertIn("cookies", mf.get("permissions", []))

    def test_versao_da_captura(self):
        mf = json.loads(_read("manifest.json").decode("utf-8"))
        major, minor = mf["version"].split(".")[:2]
        self.assertGreaterEqual((int(major), int(minor)), (2, 2))


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        self.bg = _read("background.js")

    def test_escuta_downloads_do_navegador(self):
        self.assertIn(b"chrome.downloads.onCreated.addListener", self.bg)
        self.assertIn(b"chrome.downloads.cancel(", self.bg)
        self.assertIn(b"chrome.downloads.erase(", self.bg)

    def test_so_com_opcao_ligada(self):
        self.assertIn(b"st.takeover", self.bg)

    def test_nao_pega_os_proprios_downloads(self):
        self.assertIn(b"item.byExtensionId === chrome.runtime.id", self.bg)

    def test_offline_deixa_o_navegador_baixar(self):
        # a checagem da API vem ANTES do cancelamento
        self.assertRegex(
            self.bg,
            rb"probeApi\(\)\)[\s\S]{0,300}?downloads\.cancel\(")

    def test_nao_duplica_o_que_ja_foi_enviado(self):
        # Alt+clique pode baixar sozinho no Chrome: o takeover ignora a URL
        self.assertIn(b"function markSent(", self.bg)
        self.assertIn(b"recentSends.has(url)", self.bg)
        self.assertIn(b"markSent(msg.payload.url)", self.bg)

    def test_salvar_pagina_fica_com_o_navegador(self):
        self.assertIn(b'startsWith("text/html")', self.bg)
        # no onCreated o mime pode vir vazio: o final da URL também denuncia
        self.assertIn(b'path.endsWith(".html")', self.bg)
        self.assertIn(b'path.endsWith(".htm")', self.bg)

    def test_falha_do_minidm_devolve_ao_navegador(self):
        self.assertIn(b"chrome.downloads.download({ url })", self.bg)

    def test_envia_referer_e_nome(self):
        self.assertIn(b"referer: item.referrer", self.bg)
        self.assertIn(b"filename: name", self.bg)
        self.assertIn(b"function baseName(", self.bg)


class AltCliqueTest(unittest.TestCase):
    def setUp(self):
        self.js = _read("content.js")

    def test_alt_clique_envia_o_link(self):
        self.assertIn(b"e.altKey", self.js)
        self.assertIn(b"closest(\"a[href]\")", self.js)
        # não deixa a página abrir o link
        self.assertIn(b"e.preventDefault()", self.js)
        self.assertIn(b"e.stopImmediatePropagation()", self.js)
        self.assertIn(b'type: "send-url"', self.js)

    def test_so_http_e_nunca_a_propria_pagina(self):
        self.assertIn(b"if (!/^https?:/i.test(url)) return;", self.js)
        self.assertIn(b"if (url === location.href) return;", self.js)

    def test_nao_dispara_o_download_nativo(self):
        # no Chrome o Alt+clique é "baixar link": o mousedown é cancelado
        # para o navegador não baixar em paralelo com o minidm
        self.assertIn(b'addEventListener("mousedown"', self.js)
        self.assertIn(b"if (!e.altKey || e.button !== 0) return;", self.js)


class BarraFlutuanteTest(unittest.TestCase):
    def setUp(self):
        self.js = _read("content.js")

    def test_barra_com_shadow_dom(self):
        self.assertIn(b"attachShadow", self.js)
        self.assertIn("Baixar com minidm".encode("utf-8"), self.js)
        # isolada do CSS da página (host próprio, z-index máximo)
        self.assertIn(b"data-minidm-bar", self.js)
        self.assertIn(b"2147483647", self.js)

    def test_aparece_so_em_video_grande(self):
        self.assertRegex(self.js,
                         rb"offsetWidth < 220 \|\| video\.offsetHeight < 120")
        self.assertIn(b"getBoundingClientRect", self.js)

    def test_players_spa(self):
        # vídeos criados depois também ganham a barra
        self.assertIn(b'addEventListener("mouseover"', self.js)
        self.assertIn(b"MutationObserver", self.js)

    def test_midia_direta_pela_url_exata(self):
        self.assertIn(b"video.currentSrc || video.src", self.js)
        self.assertIn(b"payload.url = src", self.js)
        # página (blob/MSE/YouTube) mantém a URL da aba p/ o yt-dlp
        self.assertIn(b"url: location.href", self.js)
        self.assertIn(b'category: "V\xc3\xaddeos"', self.js)

    def test_envia_para_o_background(self):
        self.assertIn(b'sendMessage({ type: "send-url"', self.js)
        self.assertIn(b'msg.type === "send-url"', _read("background.js"))


if __name__ == "__main__":
    unittest.main()
