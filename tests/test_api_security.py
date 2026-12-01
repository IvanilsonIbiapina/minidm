"""Segurança da API local: `Origin`/`Host` (CSRF e DNS rebinding).

A API escuta em 127.0.0.1, mas qualquer site aberto no navegador alcança o
localhost. Sem defesa, uma página qualquer consegue `POST /add` (baixar um
executável) e ler `/status` (CSRF); um domínio do atacante resolvido para
127.0.0.1 faz o mesmo (DNS rebinding).

As regras são verificadas no SERVIDOR (antes de qualquer efeito):

* ``Host`` só loopback — rebinding chega com o domínio do atacante;
* ``Origin`` só loopback (webui/WebView do APK) ou extensão do navegador;
* ``Origin: null`` (iframe sandbox/data:) é recusado;
* pedido sem ``Origin`` (curl/CLI/WebView/política do Chrome) passa.

Rodar com:  python -m unittest discover -s tests -p "test_api_security.py"
"""

from __future__ import annotations

import http.client
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from minidm.config import AppConfig
from minidm.scheduler import Scheduler
from minidm.server import App, host_allowed, make_handler, origin_allowed
from minidm.store import TaskStore


class HostAllowedTest(unittest.TestCase):
    def test_loopback_com_e_sem_porta(self):
        for h in ("127.0.0.1", "127.0.0.1:9742", "localhost",
                  "localhost:9742", "[::1]:9742", "::1"):
            self.assertTrue(host_allowed(h), h)

    def test_sem_host_passa(self):
        # HTTP/1.0 / cliente local que omite Host
        self.assertTrue(host_allowed(""))

    def test_dominio_de_fora_recusado(self):
        # DNS rebinding: o nome do atacante resolve p/ 127.0.0.1
        for h in ("evil.com", "evil.com:9742", "minidm.evil.com:9742",
                  "127.0.0.1.evil.com", "localhost.evil.com"):
            self.assertFalse(host_allowed(h), h)


class OriginAllowedTest(unittest.TestCase):
    def test_loopback_e_extensao(self):
        for o in ("http://127.0.0.1:9742", "http://localhost:9742",
                  "http://[::1]:9742", "chrome-extension://abc",
                  "moz-extension://b7f0-uuid",
                  "safari-web-extension://ABC"):
            self.assertTrue(origin_allowed(o), o)

    def test_sem_origin_passa(self):
        # curl, CLI, WebView, download do CRX pela política do Chrome
        self.assertTrue(origin_allowed(""))

    def test_site_de_fora_recusado(self):
        for o in ("https://evil.com", "http://evil.com:9742",
                  "https://127.0.0.1.evil.com",
                  "https://localhost.evil.com"):
            self.assertFalse(origin_allowed(o), o)

    def test_origin_null_recusado(self):
        # iframe sandbox e data: — vetor clássico de CSRF
        self.assertFalse(origin_allowed("null"))
        self.assertFalse(origin_allowed(" NULL "))


class ApiGuardTest(unittest.TestCase):
    """Pedidos reais contra o handler: 403 + CORS só p/ origem permitida."""

    def setUp(self):
        import shutil
        import tempfile

        self.tmp = tempfile.mkdtemp(prefix="minidm-sec-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = AppConfig(data_dir=self.tmp)
        self.store = TaskStore(self.tmp)
        self.sched = Scheduler(self.store, self.cfg)      # SEM start()
        self.app = App(self.store, self.sched, self.cfg)
        self.api = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self._stop_api)
        self.base = f"http://127.0.0.1:{self.api.server_address[1]}"

    def _stop_api(self):
        self.api.shutdown()
        self.api.server_close()

    def _get(self, path="/status", headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def _post(self, path, payload, headers=None):
        hdr = {"Content-Type": "application/json"}
        hdr.update(headers or {})
        req = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode(),
            headers=hdr, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def _raw(self, method, path, headers):
        """Pedido cru — permite forjar `Host` (urllib sempre o reescreve)."""
        host, port = "127.0.0.1", self.api.server_address[1]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.endheaders()
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            conn.close()

    # ------------------------------------------------------- leitura (GET)
    def test_status_sem_origin_passa(self):
        status, _h, body = self._get("/status")
        self.assertEqual(status, 200)
        self.assertIn("tasks", json.loads(body))

    def test_status_origem_loopback_ecoa_origin(self):
        origin = self.base                      # http://127.0.0.1:<port>
        status, hdr, _body = self._get("/status", {"Origin": origin})
        self.assertEqual(status, 200)
        self.assertEqual(hdr.get("Access-Control-Allow-Origin"), origin)
        self.assertNotEqual(hdr.get("Access-Control-Allow-Origin"), "*")

    def test_status_origem_de_site_recusada(self):
        status, hdr, body = self._get("/status",
                                      {"Origin": "https://evil.com"})
        self.assertEqual(status, 403)
        self.assertIsNone(hdr.get("Access-Control-Allow-Origin"))
        self.assertIn("error", json.loads(body))

    def test_origin_null_recusado(self):
        status, _h, _b = self._get("/status", {"Origin": "null"})
        self.assertEqual(status, 403)

    def test_extensao_permitida(self):
        status, hdr, _b = self._get(
            "/status", {"Origin": "chrome-extension://abcdef"})
        self.assertEqual(status, 200)
        self.assertEqual(hdr.get("Access-Control-Allow-Origin"),
                         "chrome-extension://abcdef")

    # ------------------------------------------------------- efeito (POST)
    def test_add_de_site_recusado_nao_enfileira(self):
        status, _h, body = self._post(
            "/add", {"url": "https://exemplo.com/x.zip"},
            {"Origin": "https://evil.com"})
        self.assertEqual(status, 403)
        self.assertIn("error", json.loads(body))
        self.assertEqual(self.store.all(), [])   # nenhum efeito colateral

    def test_add_sem_origin_continua_funcionando(self):
        status, _h, body = self._post(
            "/add", {"url": "https://exemplo.com/x.zip"})
        self.assertIn(status, (200, 201))
        self.assertTrue(json.loads(body).get("ok"))
        self.assertEqual(len(self.store.all()), 1)

    def test_post_cross_site_sem_origin_recusado(self):
        # form antigo que não manda Origin: Sec-Fetch-Site denuncia
        status, _h, _b = self._post(
            "/add", {"url": "https://exemplo.com/x.zip"},
            {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        self.assertEqual(self.store.all(), [])

    # ------------------------------------------------------- Host / rebinding
    def test_host_de_fora_recusado(self):
        status, _h, _b = self._raw(
            "GET", "/status",
            {"Host": "evil.com:9742", "Origin": "http://evil.com"})
        self.assertEqual(status, 403)

    def test_host_loopback_passa(self):
        status, hdr, _b = self._raw(
            "GET", "/status",
            {"Host": f"127.0.0.1:{self.api.server_address[1]}"})
        self.assertEqual(status, 200)

    # ------------------------------------------------------------ preflight
    def test_preflight_de_site_recusado(self):
        status, hdr, _b = self._raw(
            "OPTIONS", "/add",
            {"Host": f"127.0.0.1:{self.api.server_address[1]}",
             "Origin": "https://evil.com",
             "Access-Control-Request-Method": "POST"})
        self.assertEqual(status, 403)
        self.assertIsNone(hdr.get("Access-Control-Allow-Origin"))

    def test_preflight_de_extensao_liberado(self):
        status, hdr, _b = self._raw(
            "OPTIONS", "/add",
            {"Host": f"127.0.0.1:{self.api.server_address[1]}",
             "Origin": "chrome-extension://abcdef",
             "Access-Control-Request-Method": "POST",
             "Access-Control-Request-Headers": "content-type,x-minidm-ext"})
        self.assertEqual(status, 204)
        self.assertEqual(hdr.get("Access-Control-Allow-Origin"),
                         "chrome-extension://abcdef")
        self.assertIn("X-MiniDM-Ext", hdr.get("Access-Control-Allow-Headers", ""))


if __name__ == "__main__":
    unittest.main()
