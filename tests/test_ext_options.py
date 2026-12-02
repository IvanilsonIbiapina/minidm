"""Página de opções da extensão + preferências compartilhadas (common.js).

Até agora a porta da API (9742) estava fixa em `background.js` e
`popup.js` e não havia onde configurar nada. A página de opções usa
`chrome.storage.sync` (via `common.js`) e o background passa a ler as
mesmas chaves:

* `apiPort` — porta da API local (o minidm permite mudar `api_port`);
* `badge` — contador de mídias no ícone;
* `notifications` — aviso ao enfileirar;
* `takeover` — assumir downloads do navegador (desligado até a próxima
  versão: o checkbox fica desabilitado).

Lê os arquivos fonte como bytes (mesmo padrão de `test_ext_popup.py`) —
não executa JS. O comportamento HTTP é coberto por `test_api_security.py`
e `test_integration.py`.

Rodar com:  python -m unittest discover -s tests -p "test_ext_options.py"
"""

from __future__ import annotations

import json
import os
import unittest

from minidm.extsetup import default_ext_dir


def _read(name: str) -> bytes:
    with open(os.path.join(default_ext_dir(), name), "rb") as f:
        return f.read()


class ManifestOptionsTest(unittest.TestCase):
    def setUp(self):
        self.mf = json.loads(_read("manifest.json").decode("utf-8"))

    def test_options_ui_aponta_pagina_existente(self):
        ui = self.mf.get("options_ui") or {}
        self.assertEqual(ui.get("page"), "options.html")
        self.assertTrue(ui.get("open_in_tab"))
        self.assertTrue(os.path.isfile(
            os.path.join(default_ext_dir(), ui["page"])))

    def test_preferencias_no_storage(self):
        # storage.sync (as chaves de common.js) exige a permissão
        self.assertIn("storage", self.mf.get("permissions", []))

    def test_versao_subiu(self):
        # opções + preferências = 2.1 (a 2.0 é a última sem opções)
        major, minor = self.mf["version"].split(".")[:2]
        self.assertGreaterEqual((int(major), int(minor)), (2, 1))


class CommonDefaultsTest(unittest.TestCase):
    def test_padroes(self):
        js = _read("common.js")
        self.assertIn(b"apiPort: 9742", js)
        self.assertIn(b"notifications: true", js)
        self.assertIn(b"badge: true", js)
        self.assertIn(b"takeover: false", js)

    def test_base_da_api_e_cache(self):
        js = _read("common.js")
        self.assertIn(b"async function dmApiBase()", js)
        self.assertIn(b"async function dmSettings()", js)
        # preferências mudam ao vivo (página de opções) -> invalida o cache
        self.assertIn(b"chrome.storage.onChanged.addListener", js)
        # porta fora da faixa cai no padrão em vez de quebrar a URL
        self.assertIn(b"n >= 1 && n <= 65535", js)


class SemPortaFixaTest(unittest.TestCase):
    """Nada fixa a porta: tudo passa por `dmApiBase()`."""

    def test_js_da_extensao_nao_fixa_a_porta(self):
        for name in ("background.js", "popup.js", "options.js"):
            self.assertNotIn(b"127.0.0.1:9742", _read(name), name)

    def test_background_carrega_common(self):
        self.assertIn(b'importScripts("common.js")', _read("background.js"))

    def test_popup_carrega_common_antes_do_popup(self):
        html = _read("popup.html")
        i_common = html.find(b'src="common.js"')
        i_popup = html.find(b'src="popup.js"')
        self.assertGreaterEqual(i_common, 0)
        self.assertLess(i_common, i_popup)

    def test_options_carrega_common_antes_das_opcoes(self):
        html = _read("options.html")
        i_common = html.find(b'src="common.js"')
        i_opts = html.find(b'src="options.js"')
        self.assertGreaterEqual(i_common, 0)
        self.assertLess(i_common, i_opts)


class BackgroundUsaPreferenciasTest(unittest.TestCase):
    def test_chamadas_usam_dm_api_base(self):
        bg = _read("background.js")
        self.assertGreaterEqual(bg.count(b"dmApiBase()"), 3)

    def test_notificacao_e_badge_respeitam_as_opcoes(self):
        bg = _read("background.js")
        self.assertIn(b"function notify(", bg)
        self.assertIn(b"st.notifications", bg)
        self.assertIn(b"st.badge", bg)

    def test_abre_a_pagina_de_opcoes(self):
        bg = _read("background.js")
        self.assertIn(b"chrome.runtime.openOptionsPage()", bg)


class OptionsPageTest(unittest.TestCase):
    def test_campos_e_rotulos(self):
        html = _read("options.html")
        for cid in (b"apiPort", b"testBtn", b"badge", b"notifications",
                    b"takeover", b"saveBtn", b"resetBtn", b"saveStatus",
                    b"testStatus", b"ver"):
            self.assertIn(b'id="' + cid + b'"', html, cid)
        for cid in (b"apiPort", b"badge", b"notifications", b"takeover"):
            self.assertIn(b'for="' + cid + b'"', html, cid)

    def test_acessibilidade(self):
        html = _read("options.html")
        self.assertIn(b'aria-live="polite"', html)
        self.assertIn(b'role="status"', html)
        # alvos de toque >= 36px (regra da casa)
        self.assertIn(b"min-height: 36px", html)
        self.assertIn(b":focus-visible", html)

    def test_takeover_ligado(self):
        html = _read("options.html")
        # a Frente B ligou a opção: nada de checkbox desabilitado
        self.assertRegex(html, rb'id="takeover"[^>]*type="checkbox"')
        self.assertNotRegex(html, rb'id="takeover"[^>]*disabled')

    def test_opcoes_js_salva_e_testa(self):
        js = _read("options.js")
        self.assertIn(b"chrome.storage.sync.set", js)
        self.assertIn(b"X-MiniDM-Ext", js)
        self.assertIn(b"/status", js)
        self.assertIn(b"setStatus(", js)
        # o takeover agora vem do checkbox (Frente B)
        self.assertIn(b'takeover: $("#takeover").checked', js)


if __name__ == "__main__":
    unittest.main()
