"""Testes da evolução da GUI (minidm/gui.py) + visualizador (player.py).

Só a lógica pura e o construtor de comando do player — sem abrir janelas
(tkinter exibe display; aqui validamos o que dá p/ validar sem GUI):

* `_best_playable` escolhe a melhor qualidade (maior resolução/banda);
* `_kind_badge` monta o rótulo de tipo/qualidade;
* `progress_bar`/`sort_rows` desenham e ordenam a lista (lógica pura);
* `dashboard.eta` calcula o tempo restante (casos-limite);
* `dnd.urls_from_*` convertem drop/colagem em URLs (formato Windows);
* `theme.resolve`/`next_theme` alternam claro/escuro;
* contraste WCAG do tema CLARO (≥4.5:1) e do tema ESCURO em todo par
  de texto (fundos reais, inclusive `select_bg`);
* hover da fila: realce por linha, seleção vence, sem repintar à toa;
* API local vem **ligada por padrão** (`api_enabled`);
* `player._fit_box` escala mantendo proporção e pares;
* `player.play_in_frame` monta o comando do ffmpeg e sobe sem ffmpeg.

Rodar:

    python -m unittest discover -s tests -p "test_gui.py" -v
"""

from __future__ import annotations

import json
import os
import queue
import tempfile
import threading
import time
import unittest
from unittest import mock

try:
    import tkinter  # noqa: F401
except ImportError:
    # GUI precisa de tkinter; ambiente headless da CI sem ele pula o módulo
    raise unittest.SkipTest("tkinter indisponível neste ambiente")

from minidm import player
from minidm.config import AppConfig
from minidm.dashboard import eta, eta_seconds
from minidm.dnd import read_url_file, urls_from_clipboard, urls_from_drop
from minidm.gui import (MinidmApp, SpeedHistory, _best_playable,
                        clamp_geometry, clamp_panel_width, detail_rows,
                        kind_badge, normalize_geometry, progress_bar,
                        selection_summary, sort_rows)
from minidm.theme import DARK, LIGHT, next_theme, resolve


def _q(**kw):
    base = {"url": "http://x/v", "label": "x", "kind": "file",
            "bandwidth": None, "resolution": None, "audio_only": False}
    base.update(kw)
    return base


class TestBestPlayable(unittest.TestCase):
    def test_maior_resolucao_vence(self):
        res = {"qualities": [
            _q(label="360p", resolution="640x360", bandwidth=500000),
            _q(label="1080p", resolution="1920x1080", bandwidth=4000000),
            _q(label="720p", resolution="1280x720", bandwidth=2000000),
        ]}
        _, q = _best_playable(res)
        self.assertEqual(q["label"], "1080p")

    def test_audio_puro_perde_pra_video(self):
        res = {"qualities": [
            _q(label="áudio", audio_only=True, bandwidth=9000000),
            _q(label="720p", resolution="1280x720", bandwidth=1000000),
        ]}
        _, q = _best_playable(res)
        self.assertEqual(q["label"], "720p")

    def test_bandwidth_desempata(self):
        res = {"qualities": [
            _q(label="a", resolution="1280x720", bandwidth=1000),
            _q(label="b", resolution="1280x720", bandwidth=9000),
        ]}
        _, q = _best_playable(res)
        self.assertEqual(q["label"], "b")

    def test_sem_qualidades(self):
        self.assertIsNone(_best_playable({"qualities": []}))


class TestKindBadge(unittest.TestCase):
    def test_hls_com_qualidade(self):
        self.assertEqual(kind_badge({"kind": "hls",
                                      "quality_label": "1080p"}),
                         "HLS 1080p")

    def test_dash_sem_qualidade(self):
        self.assertEqual(kind_badge({"kind": "dash",
                                      "quality_label": ""}), "DASH")

    def test_arquivo_direto_extensao(self):
        self.assertEqual(
            kind_badge({"kind": "file", "filename": "filme.mkv"}),
            "MKV")

    def test_arquivo_sem_extensao(self):
        self.assertEqual(kind_badge({"kind": "file",
                                      "filename": "sem_ext"}),
                         "arq")


class TestPlayerFit(unittest.TestCase):
    def test_mantem_proporcao_e_par(self):
        # 1920x1080 cabe em 640x360 -> 640x360 (ambos pares)
        self.assertEqual(player._fit_box(1920, 1080, 640, 360), (640, 360))
        # retrato: altura é o limite
        w, h = player._fit_box(360, 1080, 640, 360)
        self.assertLessEqual(h, 360)
        self.assertLessEqual(w, 640)

    def test_dimensoes_sempre_pares(self):
        for sw, sh in ((1919, 1079), (100, 333), (7, 9)):
            w, h = player._fit_box(sw, sh, 640, 360)
            self.assertEqual(w % 2, 0, f"{sw}x{sh} -> w={w}")
            self.assertEqual(h % 2, 0, f"{sw}x{sh} -> h={h}")

    def test_fonte_invalida_nao_quebra(self):
        w, h = player._fit_box(0, 0, 640, 360)
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)


class TestPlayerStart(unittest.TestCase):
    def test_sem_ffmpeg_levanta(self):
        with mock.patch.object(player, "ffmpeg_bin", return_value=None):
            with self.assertRaises(RuntimeError):
                player.play_in_frame(mock.Mock(), "http://x/v.mp4")

    def test_comando_ffmpeg_monta_headers(self):
        """Confere a estrutura do comando sem rodar o ffmpeg de verdade."""
        captured = {}

        class _H:
            def __init__(self):
                self.width = 640
                self.height = 360

            def start(self, cmd):
                captured["cmd"] = cmd

        fake_canvas = mock.Mock()
        with mock.patch.object(player, "ffmpeg_bin", return_value="/ff"), \
             mock.patch.object(player, "_ensure_canvas",
                               return_value=fake_canvas), \
             mock.patch.object(player, "PreviewHandle",
                               lambda c, w, h: _H()):
            player.play_in_frame(mock.Mock(), "http://x/master.m3u8",
                                 referer="http://página",
                                 user_agent="UA", proxy="http://p:1")
        cmd = captured["cmd"]
        self.assertEqual(cmd[0], "/ff")
        self.assertIn("-i", cmd)
        self.assertIn("http://x/master.m3u8", cmd)
        self.assertIn("-headers", cmd)
        self.assertIn("Referer: http://página\r\n", cmd)
        self.assertIn("-user_agent", cmd)
        self.assertIn("-http_proxy", cmd)
        self.assertIn("rawvideo", cmd)


def _row(**kw):
    """Linha no formato do `scheduler.snapshot()` p/ testar a lógica da UI."""
    base = {"id": "t1", "filename": "arq.mp4", "state": "queued",
            "kind": "file", "quality_label": "", "profile": "",
            "progress": 0.0, "received": 0, "total": None, "speed": 0.0,
            "segments_done": 0, "segments_total": 0}
    base.update(kw)
    return base


class TestProgressBar(unittest.TestCase):
    def test_metade_cheia(self):
        self.assertEqual(progress_bar(0.5, 10), "█" * 5 + "░" * 5)

    def test_valores_fora_do_intervalo_sao_cortados(self):
        self.assertEqual(progress_bar(-1, 4), "░" * 4)
        self.assertEqual(progress_bar(2, 4), "█" * 4)
        self.assertEqual(progress_bar(None, 4), "░" * 4)

    def test_nan_nao_quebra(self):
        import math

        self.assertEqual(progress_bar(math.nan, 6), "░" * 6)

    def test_largura_fixa(self):
        self.assertEqual(len(progress_bar(0.33, 20)), 20)


class TestSortRows(unittest.TestCase):
    def setUp(self):
        self.rows = [
            _row(id="a", filename="zebra.mp4", state="done", progress=1.0,
                 received=100, total=100),
            _row(id="b", filename="apple.mp4", state="downloading",
                 progress=0.5, received=50, total=100, speed=10.0),
            _row(id="c", filename="mid.mp4", state="queued"),
        ]

    def test_nome_asc(self):
        out = sort_rows(self.rows, "arquivo", True)
        self.assertEqual([r["id"] for r in out], ["b", "c", "a"])

    def test_progresso_desc(self):
        out = sort_rows(self.rows, "pct", False)
        self.assertEqual([r["id"] for r in out], ["a", "b", "c"])

    def test_eta_sem_estimativa_fica_no_fim_nos_dois_sentidos(self):
        # "c" não tem total -> sem ETA -> sempre no fim
        out = sort_rows(self.rows, "eta", True)
        self.assertEqual(out[-1]["id"], "c")
        out = sort_rows(self.rows, "eta", False)
        self.assertEqual(out[-1]["id"], "c")
        # com estimativa: menor ETA primeiro (asc) / maior primeiro (desc)
        self.assertEqual(out[0]["id"], "b")

    def test_coluna_desconhecida_devolve_a_mesma_lista(self):
        self.assertIs(sort_rows(self.rows, "nao_existe"), self.rows)


class TestEta(unittest.TestCase):
    def test_sem_total_ou_parado_e_none(self):
        self.assertIsNone(eta_seconds(0, None, 100))
        self.assertIsNone(eta_seconds(0, 100, 0))

    def test_completo_e_zero(self):
        self.assertEqual(eta_seconds(100, 100, 10), 0.0)
        self.assertEqual(eta(100, 100, 10), "00:00")

    def test_calculo_simples(self):
        self.assertEqual(eta_seconds(0, 100, 10), 10.0)
        self.assertEqual(eta(0, 3672, 1), "01:01:12")

    def test_mais_de_um_dia(self):
        self.assertEqual(eta(0, 200000, 1), ">1d")

    def test_parado_mostra_tracos(self):
        self.assertEqual(eta(50, 100, 0.0), "--:--")


class TestDndParsing(unittest.TestCase):
    """Drop/colagem de URLs (minidm.dnd) — puro, sem GUI."""

    def test_urls_diretas_no_drop(self):
        self.assertEqual(
            urls_from_drop("https://a.com/v http://b.com/x"),
            ["https://a.com/v", "http://b.com/x"])

    def test_caminho_com_espaco_entre_chaves(self):
        # formato do Windows: {C:\Users\a\meu video.url} — mas o arquivo
        # não existe aqui -> sem URL (não quebra)
        self.assertEqual(urls_from_drop("{C:\\Users\\a\\meu video.url}"), [])

    def test_ignora_lixo_e_arquivos_de_midia(self):
        self.assertEqual(urls_from_drop("ola mundo.txt"), [])
        self.assertEqual(urls_from_drop(""), [])
        self.assertEqual(urls_from_drop("   "), [])

    def test_colagem_multiplas_linhas(self):
        text = "veja\nhttps://c.com/y\nftp://no\nhttp://d.com/z"
        self.assertEqual(urls_from_clipboard(text),
                         ["https://c.com/y", "http://d.com/z"])

    def test_colagem_com_aspas(self):
        self.assertEqual(urls_from_clipboard('"https://a.com/v"'),
                         ["https://a.com/v"])

    def test_colagem_vazia(self):
        self.assertEqual(urls_from_clipboard(None), [])
        self.assertEqual(urls_from_clipboard(""), [])

    def test_magnet_no_drop_e_na_colagem(self):
        m = ("magnet:?xt=urn:btih:" + "a" * 40 +
             "&dn=Meu+Filme&tr=udp%3A%2F%2Ft.ex%3A6969")
        self.assertEqual(urls_from_drop(m), [m])
        self.assertEqual(urls_from_clipboard(m), [m])
        # linhas de contexto são ignoradas; o magnet sai byte a byte
        self.assertEqual(urls_from_clipboard("olha:\n" + m), [m])

    def test_atalho_url_lê_o_interno(self):
        tmp = tempfile.mkdtemp(prefix="minidm-dnd-")
        p = os.path.join(tmp, "video.url")
        with open(p, "w", encoding="utf-8") as f:
            f.write("[InternetShortcut]\nURL=https://site.com/filme\n")
        self.assertEqual(read_url_file(p), "https://site.com/filme")
        # o drop lê o atalho e devolve a URL
        self.assertEqual(urls_from_drop("{" + p + "}"),
                         ["https://site.com/filme"])

    def test_atalho_inexistente_vazio(self):
        self.assertEqual(read_url_file("/nao/existe.url"), "")


class TestTema(unittest.TestCase):
    """Paletas claro/escuro (minidm.theme)."""

    def test_resolve_por_nome(self):
        self.assertEqual(resolve("dark").name, "dark")
        self.assertEqual(resolve("light").name, "light")

    def test_auto_e_desconhecido_caem_no_claro(self):
        self.assertIs(resolve("auto"), LIGHT)
        self.assertIs(resolve(""), LIGHT)
        self.assertIs(resolve("qualquer-coisa"), LIGHT)

    def test_next_theme_alterna(self):
        self.assertEqual(next_theme("light"), "dark")
        self.assertEqual(next_theme("dark"), "light")
        # config antiga/quebrada -> primeiro clique já dá escuro
        self.assertEqual(next_theme("auto"), "dark")

    def test_paletas_têm_todas_as_cores(self):
        for pal in (resolve("light"), resolve("dark")):
            for field in ("window", "frame", "surface", "text", "accent",
                          "row_even", "row_odd", "hover_even", "hover_odd",
                          "select_bg", "entry_bg"):
                self.assertTrue(getattr(pal, field).startswith("#"),
                                f"{pal.name}.{field}")


def _luminancia(h: str) -> float:
    """WCAG 2.1 — luminância relativa de um #hex (puro)."""
    h = h.lstrip("#")
    ch = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    ch = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
          for c in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def _contraste(a: str, b: str) -> float:
    """WCAG 2.1 — razão de contraste pela luminância relativa (puro)."""
    la, lb = _luminancia(a), _luminancia(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


class TestContrasteLight(unittest.TestCase):
    """WCAG AA (≥4.5:1) em TODO par de texto do tema claro.

    Fundos = onde a cor aparece na UI, inclusive `select_bg` (a tag de
    estado pode pintar por cima do estilo `selected`) e as listras de
    hover. Texto branco dos toasts mede o MESMO nº (razão é simétrica).
    """

    FUNDOS = ("window", "frame", "surface", "row_even", "row_odd",
              "select_bg", "entry_bg", "list_bg", "hover_even", "hover_odd")
    TEXTO = ("text", "text_dim", "accent", "accent_dark", "success", "warn",
             "error")
    PARES_EXTRAS = (("heading_fg", "heading_bg"), ("entry_fg", "entry_bg"),
                    ("list_fg", "list_bg"), ("list_fg", "select_bg"),
                    ("text", "heading_bg"))

    def test_cor_de_texto_sobre_qualquer_fundo(self):
        for fg in self.TEXTO:
            for bg in self.FUNDOS:
                with self.subTest(fg=fg, bg=bg):
                    r = _contraste(getattr(LIGHT, fg), getattr(LIGHT, bg))
                    self.assertGreaterEqual(
                        r, 4.5, f"{fg} {getattr(LIGHT, fg)} sobre {bg} "
                        f"{getattr(LIGHT, bg)} = {r:.2f}:1")

    def test_rótulos_de_widget(self):
        for fg, bg in self.PARES_EXTRAS:
            with self.subTest(fg=fg, bg=bg):
                r = _contraste(getattr(LIGHT, fg), getattr(LIGHT, bg))
                self.assertGreaterEqual(r, 4.5, f"{fg} sobre {bg} = {r:.2f}")

    def test_texto_branco_dos_toasts(self):
        for campo in ("accent", "success", "warn", "error"):
            with self.subTest(campo=campo):
                r = _contraste("#ffffff", getattr(LIGHT, campo))
                self.assertGreaterEqual(
                    r, 4.5, f"branco sobre {campo} "
                    f"{getattr(LIGHT, campo)} = {r:.2f}:1")


class TestContrasteDark(unittest.TestCase):
    """WCAG AA (≥4.5:1) em TODO par de texto do tema escuro.

    Mesmos padrões do claro: fundos = onde a cor aparece na UI, inclusive
    `select_bg` (a tag de estado pode pintar por cima do estilo
    `selected`) e as listras de hover. Duas diferenças, porque o uso no
    tema escuro é distinto:

    * `accent` aqui é SÓ cor de fundura (barra de progresso, botão ativo,
      fundo do toast) — `gui.py` nunca o desenha como texto (o azul de
      texto é `accent_dark`); ele é coberto como não-texto (≥3:1) e como
      fundo do toast;
    * o texto dos toasts no escuro é ESCURO (`gui._toast`): as cores de
      toast são claras o bastante para o branco reprovar (2,27:1 no
      âmbar) e escuras o bastante para reprovar como texto sobre
      `select_bg` — os dois lados não dá para satisfazer com branco.
    """

    FUNDOS = ("window", "frame", "surface", "row_even", "row_odd",
              "select_bg", "entry_bg", "list_bg", "hover_even", "hover_odd")
    TEXTO = ("text", "text_dim", "accent_dark", "success", "warn", "error")
    PARES_EXTRAS = (("heading_fg", "heading_bg"), ("entry_fg", "entry_bg"),
                    ("list_fg", "list_bg"), ("list_fg", "select_bg"),
                    ("text", "heading_bg"))
    TOAST_FG = "#14161a"              # gui._toast usa no tema escuro

    def test_cor_de_texto_sobre_qualquer_fundo(self):
        for fg in self.TEXTO:
            for bg in self.FUNDOS:
                with self.subTest(fg=fg, bg=bg):
                    r = _contraste(getattr(DARK, fg), getattr(DARK, bg))
                    self.assertGreaterEqual(
                        r, 4.5, f"{fg} {getattr(DARK, fg)} sobre {bg} "
                        f"{getattr(DARK, bg)} = {r:.2f}:1")

    def test_rótulos_de_widget(self):
        for fg, bg in self.PARES_EXTRAS:
            with self.subTest(fg=fg, bg=bg):
                r = _contraste(getattr(DARK, fg), getattr(DARK, bg))
                self.assertGreaterEqual(r, 4.5, f"{fg} sobre {bg} = {r:.2f}")

    def test_texto_escuro_dos_toasts(self):
        for campo in ("accent", "success", "warn", "error"):
            with self.subTest(campo=campo):
                r = _contraste(self.TOAST_FG, getattr(DARK, campo))
                self.assertGreaterEqual(
                    r, 4.5, f"{self.TOAST_FG} sobre {campo} "
                    f"{getattr(DARK, campo)} = {r:.2f}:1")

    def test_accent_nao_texto(self):
        # preenchimento da barra/botão: não-texto importante >= 3:1
        for bg in ("progress_trough", "surface", "frame"):
            with self.subTest(bg=bg):
                r = _contraste(DARK.accent, getattr(DARK, bg))
                self.assertGreaterEqual(
                    r, 3.0, f"accent sobre {bg} = {r:.2f}:1")

    def test_tema_escuro_continua_escuro(self):
        # clarear o texto não pode virar tema claro: fundos seguem ≤ L 0,10
        for campo in self.FUNDOS + ("heading_bg", "progress_trough"):
            with self.subTest(campo=campo):
                L = _luminancia(getattr(DARK, campo))
                self.assertLessEqual(L, 0.10, f"{campo} L={L:.3f}")


class TestHoverLinha(unittest.TestCase):
    """Hover da fila (Treeview): realce por linha + seleção vence.

    Sem janelas: uma árvore falsa só com o que `_hover_set`/`_retag_row`
    tocam (`item`/`selection`).
    """

    class _Tree:
        def __init__(self):
            self.tags = {"r1": ("even",), "r2": ("odd", "down"),
                         "r3": ("even", "error")}
            self.sel = ()
            self.item_calls = 0

        def item(self, iid, option=None, **kw):
            self.item_calls += 1
            if iid not in self.tags:          # linha deletada: igual ao tk
                raise tkinter.TclError("invalid item id")
            if option == "tags":
                return list(self.tags[iid])
            if "tags" in kw:
                self.tags[iid] = tuple(kw["tags"])

        def selection(self):
            return self.sel

    def _app(self):
        f = MinidmApp.__new__(MinidmApp)
        f._hover_iid = None
        f._update_toolbar_state = mock.Mock()
        f.tree = self._Tree()
        return f

    def test_realça_a_linha_e_devolve_a_anterior_ao_normal(self):
        f = self._app()
        MinidmApp._hover_set(f, "r1")
        self.assertEqual(f.tree.tags["r1"], ("hover-even",))
        MinidmApp._hover_set(f, "r2")
        self.assertEqual(f.tree.tags["r1"], ("even",))
        # tag de estado intacto + realce na mesma paridade (ímpar)
        self.assertEqual(f.tree.tags["r2"], ("hover-odd", "down"))

    def test_mesma_linha_não_repinta(self):
        f = self._app()
        MinidmApp._hover_set(f, "r1")
        chamadas = f.tree.item_calls
        MinidmApp._hover_set(f, "r1")     # Motion sem trocar de linha
        self.assertEqual(f.tree.item_calls, chamadas)

    def test_seleção_vence_o_hover(self):
        f = self._app()
        f.tree.sel = ("r1",)
        MinidmApp._hover_set(f, "r1")
        self.assertEqual(f.tree.tags["r1"], ("even",), "selecionada não realça")
        # selecionar depois de realçar tira o realce na hora
        f2 = self._app()
        MinidmApp._hover_set(f2, "r3")
        self.assertEqual(f2.tree.tags["r3"], ("hover-even", "error"))
        f2.tree.sel = ("r3",)
        MinidmApp._on_tree_select(f2, None)
        self.assertEqual(f2.tree.tags["r3"], ("even", "error"))

    def test_sair_da_lista_limpa_o_realce(self):
        f = self._app()
        MinidmApp._hover_set(f, "r2")
        MinidmApp._on_row_leave(f, None)
        self.assertIsNone(f._hover_iid)
        self.assertEqual(f.tree.tags["r2"], ("odd", "down"))

    def test_linha_sumida_não_explode(self):
        f = self._app()
        f._hover_iid = "fantasma"
        MinidmApp._retag_row(f, "fantasma")   # TclError do tk é engolido


class TestApiDefault(unittest.TestCase):
    def test_api_vem_ligada(self):
        self.assertTrue(AppConfig().api_enabled)

    def test_config_antiga_sem_o_campo_continua_ligada(self):
        # config.json gravado antes do campo -> padrão True (só ativa)
        tmp = tempfile.mkdtemp(prefix="minidm-api-")
        with open(os.path.join(tmp, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"api_port": 9999, "max_concurrent": 1}, f)
        cfg = AppConfig.load(tmp)
        self.assertTrue(cfg.api_enabled)
        self.assertEqual(cfg.api_port, 9999)

    def test_escolha_desligada_e_preservada(self):
        tmp = tempfile.mkdtemp(prefix="minidm-api-")
        cfg = AppConfig(data_dir=tmp, api_enabled=False)
        cfg.save()
        self.assertFalse(AppConfig.load(tmp).api_enabled)


class TestExtFirstRunFlag(unittest.TestCase):
    """Consentimento do 1º uso: a oferta da extensão é feita uma vez."""

    def test_oferta_ainda_nao_foi_feita(self):
        self.assertFalse(AppConfig().ext_setup_done)

    def test_config_antiga_sem_o_campo_nao_foi_ofertada(self):
        tmp = tempfile.mkdtemp(prefix="minidm-ext-")
        with open(os.path.join(tmp, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"api_port": 9999}, f)
        self.assertFalse(AppConfig.load(tmp).ext_setup_done)

    def test_consentimento_registrado_sobrevive(self):
        tmp = tempfile.mkdtemp(prefix="minidm-ext-")
        AppConfig(data_dir=tmp, ext_setup_done=True).save()
        self.assertTrue(AppConfig.load(tmp).ext_setup_done)


class TestSnapshotThread(unittest.TestCase):
    """A snapshot (lock de arquivo + disco) roda em THREAD — a UI só
    renderiza o cache. Garantia da responsividade: nenhum caminho de
    render toca no lock da fila na thread da tkinter."""

    @staticmethod
    def _app():
        """MinidmApp sem janela (padrão do test_tray) + attrs da snapshot."""
        f = MinidmApp.__new__(MinidmApp)
        f._snap_q = queue.Queue(maxsize=1)
        f._snap_last = []
        f._snap_err = ""
        f._snap_stop = threading.Event()
        f._snap_wake = threading.Event()
        f.sched = mock.Mock()
        f._status = mock.Mock()
        return f

    @staticmethod
    def _app_com_widgets(f):
        """Atributos que o `_refresh` lê — todos mocks (sem display)."""
        f._speed_smooth = {}
        f._filter_category = ""
        f._search = ""
        f._sort_col = ""
        f._update_sidebar = mock.Mock()
        f._schedule = mock.Mock()
        f.tree = mock.Mock()
        f.tree.get_children.return_value = ()
        f.tree.selection.return_value = ()
        f.pbar = mock.MagicMock()   # pbar["value"] = … (item assignment)
        f.var_eta_total = mock.Mock()
        f.var_speed = mock.Mock()
        f.config_app = mock.Mock(throttle_bps=0, max_concurrent=1,
                                 max_connections=8)
        return f

    @staticmethod
    def _run_uma_rodada(f, timeout=3.0):
        """Roda o loop da produtora até publicar (ou dar tempo)."""
        f._snap_wake.set()
        th = threading.Thread(target=f._snapshot_loop, daemon=True)
        th.start()
        deadline = time.monotonic() + timeout
        try:
            while f._snap_q.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            f._snap_stop.set()
            f._snap_wake.set()          # acorda p/ sair do wait
            th.join(timeout=3.0)
        f._snap_stop.clear()            # libera p/ a próxima rodada
        return not th.is_alive()

    def test_refresh_da_ui_nunca_toca_no_lock_da_fila(self):
        f = self._app_com_widgets(self._app())
        MinidmApp._refresh(f, reschedule=False)
        f.sched.snapshot.assert_not_called()   # sem snapshot na UI

    def test_refresh_now_acorda_a_produtora(self):
        f = self._app_com_widgets(self._app())
        MinidmApp._refresh_now(f)
        self.assertTrue(f._snap_wake.is_set())

    def test_produtora_publica_e_ui_drena(self):
        f = self._app()
        f.sched.snapshot.return_value = [{"id": "a", "state": "done"}]
        parada = self._run_uma_rodada(f)
        self.assertTrue(parada, "loop não saiu com o stop")
        f._drain_snapshot()
        self.assertEqual(f._snap_last, [{"id": "a", "state": "done"}])
        f._status.assert_not_called()

    def test_erro_de_lock_vira_aviso_sem_matar_a_thread(self):
        f = self._app()
        f.sched.snapshot.side_effect = TimeoutError(
            "outra instância do minidm segura a fila")
        parada = self._run_uma_rodada(f)
        self.assertTrue(parada, "erro não pode derrubar a produtora")
        f._drain_snapshot()
        self.assertEqual(f._snap_last, [])          # cache preservado
        f._status.assert_called_once()
        msg = f._status.call_args[0][0]
        self.assertIn("Fila:", msg)
        self.assertIn("segura a fila", msg)
        # drenar de novo não repete o aviso (só quando o erro muda)
        f._drain_snapshot()
        f._status.assert_called_once()

    def test_segunda_rodada_substitui_a_velha(self):
        # fila de 1: a produtora derruba a snapshot anterior antes de
        # publicar — a UI sempre vê o estado MAIS NOVO
        f = self._app()
        f.sched.snapshot.side_effect = [[{"id": "velha"}],
                                        [{"id": "nova"}]]
        self._run_uma_rodada(f)
        f._drain_snapshot()
        self.assertEqual(f._snap_last, [{"id": "velha"}])
        self._run_uma_rodada(f)
        f._drain_snapshot()
        self.assertEqual(f._snap_last, [{"id": "nova"}])


class TestBrowseViaGui(unittest.TestCase):
    """POST /browse da webui: o askdirectory da GUI roda no mainloop.

    A API atende numa thread HTTP e o `filedialog` precisa do thread
    que owns o root — `_browse_via_gui` encaia o diálogo via `after`
    e devolve o caminho pela fila (aqui o `after` é síncrono e o Tk
    é mockado: sem janela de verdade).
    """

    @staticmethod
    def _app(after_dispara=True):
        f = MinidmApp.__new__(MinidmApp)
        f.after = (lambda ms, fn: fn()) if after_dispara \
            else (lambda ms, fn: None)     # mainloop "dormindo"
        return f

    def test_devolve_o_caminho_escolhido(self):
        f = self._app()
        inicial = tempfile.gettempdir()             # existe de verdade
        with mock.patch("minidm.gui.filedialog.askdirectory",
                        return_value="/Downloads/Filmes") as ad:
            d = MinidmApp._browse_via_gui(f, inicial)
        self.assertEqual(d, "/Downloads/Filmes")
        # initialdir só entra se o caminho existe (evita TclError)
        self.assertEqual(ad.call_args[1]["initialdir"], inicial)

    def test_initial_morto_ca_na_home(self):
        f = self._app()
        morto = os.path.join(tempfile.gettempdir(), "nao-existe-minidm")
        with mock.patch("minidm.gui.filedialog.askdirectory",
                        return_value="/x") as ad:
            MinidmApp._browse_via_gui(f, morto)
        self.assertEqual(ad.call_args[1]["initialdir"],
                         os.path.expanduser("~"))

    def test_cancelar_devolve_vazio(self):
        # "" = usuário cancelou: o JS não preenche o campo
        f = self._app()
        with mock.patch("minidm.gui.filedialog.askdirectory",
                        return_value=""):
            self.assertEqual(MinidmApp._browse_via_gui(f), "")

    def test_mainloop_dormindo_vira_mensagem_clara(self):
        # after nunca dispara (mainloop parado) → timeout vira erro
        # acionável p/ o 503 do /browse, sem travar a thread p/ sempre
        f = self._app(after_dispara=False)
        with mock.patch("queue.Queue.get", side_effect=queue.Empty):
            with self.assertRaises(RuntimeError) as ctx:
                MinidmApp._browse_via_gui(f)
        self.assertIn("não respondeu", str(ctx.exception))


class TestLayoutPersistido(unittest.TestCase):
    """Geometria/painel salvos: puros (sem janela) e à prova de config torta."""

    def test_padroes_da_config(self):
        cfg = AppConfig()
        self.assertEqual(cfg.gui_geometry, "")
        self.assertTrue(cfg.gui_panel)
        self.assertEqual(cfg.gui_panel_width, 320)

    def test_geometria_valida_passa(self):
        self.assertEqual(normalize_geometry("1080x620+120+80"),
                         "1080x620+120+80")
        self.assertEqual(normalize_geometry(" 1280x720-10+40 "),
                         "1280x720-10+40")

    def test_geometria_estranha_cai_no_padrao(self):
        for ruim in ("", None, "abc", "1x1", "1080x620+", "1080 x 620",
                     "100000x620", "1080x100000"):
            self.assertEqual(normalize_geometry(ruim), "", ruim)

    def test_janela_salva_fora_da_tela_volta_pra_dentro(self):
        # monitor externo desconectado: 1920x1080 em +3000+2000 numa tela
        # 1366x768 -> encolhe e gruda no canto
        self.assertEqual(clamp_geometry("1920x1080+3000+2000", 1366, 768),
                         "1366x768+0+0")
        self.assertEqual(clamp_geometry("1080x620+900+500", 1366, 768),
                         "1080x620+286+148")

    def test_largura_do_painel_tem_limites(self):
        self.assertEqual(clamp_panel_width(300), 300)
        self.assertEqual(clamp_panel_width(10), 240)
        self.assertEqual(clamp_panel_width(9999), 620)
        self.assertEqual(clamp_panel_width("x"), 320)
        self.assertEqual(clamp_panel_width(None), 320)


class TestSpeedHistory(unittest.TestCase):
    """Série do gráfico: só as últimas N amostras, sem lixo."""

    def test_guarda_so_as_ultimas(self):
        h = SpeedHistory(3)
        for v in (1, 2, 3, 4, 5):
            h.push(v)
        self.assertEqual(h.values(), [3.0, 4.0, 5.0])
        self.assertEqual(h.peak(), 5.0)

    def test_valores_estranhos_viram_zero(self):
        h = SpeedHistory(4)
        h.push(None)
        h.push("x")
        h.push(float("nan"))
        h.push(-5)
        self.assertEqual(h.values(), [0.0, 0.0, 0.0, 0.0])
        self.assertEqual(h.peak(), 0.0)

    def test_vazio_nao_quebra(self):
        h = SpeedHistory()
        self.assertEqual(h.values(), [])
        self.assertEqual(h.peak(), 0.0)
        h.clear()
        self.assertEqual(h.values(), [])


class TestDetailRows(unittest.TestCase):
    """Campos do painel lateral a partir da linha do snapshot."""

    def test_sem_selecao_nao_tem_campos(self):
        self.assertEqual(detail_rows(None), [])
        self.assertEqual(detail_rows({}), [])

    def test_baixando_mostra_progresso_velocidade_e_restante(self):
        pares = dict(detail_rows(_row(
            state="downloading", progress=0.5, received=5_000_000,
            total=10_000_000, speed=1_000_000, dest_dir="/x",
            url="http://x/v.mp4")))
        self.assertEqual(pares["Arquivo"], "arq.mp4")
        self.assertEqual(pares["Estado"], "baixando")
        self.assertIn("50.0%", pares["Progresso"])
        self.assertIn("/s", pares["Velocidade"])
        self.assertIn("Restante", pares)
        self.assertEqual(pares["Pasta"], "/x")
        self.assertEqual(pares["URL"], "http://x/v.mp4")

    def test_ao_vivo_com_total_desconhecido(self):
        pares = dict(detail_rows(_row(
            state="downloading", live=True, received=4_000, total=None)))
        self.assertEqual(pares["Estado"], "ao vivo")
        self.assertIn("desconhecido", pares["Progresso"])

    def test_erro_e_aviso_aparecem_no_fim(self):
        pares = detail_rows(_row(state="error", error="HTTP 404",
                                 warn="dn≠info.name"))
        rotulos = [k for k, _ in pares]
        self.assertIn("Erro", rotulos)
        self.assertIn("Aviso", rotulos)
        self.assertEqual(rotulos[-1], "Erro")

    def test_tipo_nao_repete_a_qualidade(self):
        # kind_badge já devolve "HLS 1080p" — o painel não duplica
        pares = dict(detail_rows(_row(kind="hls", quality_label="1080p")))
        self.assertEqual(pares["Tipo"], "HLS 1080p")

    def test_torrent_lista_os_arquivos(self):
        pares = dict(detail_rows(_row(
            kind="file", files=[{"path": "a.mkv", "bytes": 10},
                                {"path": "b.srt", "bytes": 1}])))
        self.assertIn("2 arquivo(s)", pares["Torrent"])
        self.assertIn("a.mkv", pares["Torrent"])

    def test_torrent_mostra_a_selecao(self):
        files = [{"path": "a.mkv", "bytes": 10},
                 {"path": "b.srt", "bytes": 1}]
        pares = dict(detail_rows(_row(files=files, select=[2])))
        self.assertIn("1 de 2 arquivo(s)", pares["Torrent"])
        self.assertIn("b.srt", pares["Torrent"])

    def test_sha_longo_e_cortado(self):
        pares = dict(detail_rows(_row(sha256="a" * 64)))
        self.assertEqual(pares["SHA-256"], "a" * 32 + "…")

    def test_pagina_nao_repete_a_url_da_midia(self):
        pares = dict(detail_rows(_row(url="http://x/p", origin_url="http://x/p")))
        self.assertNotIn("Página", pares)
        pares = dict(detail_rows(_row(url="http://x/v.mp4",
                                      origin_url="http://x/p")))
        self.assertEqual(pares["Página"], "http://x/p")


class TestSelectionSummary(unittest.TestCase):
    """Resumo do que o torrent vai baixar (painel e diálogo)."""

    def test_vazio_nao_tem_resumo(self):
        self.assertEqual(selection_summary(None, []), "")
        self.assertEqual(selection_summary([], [1]), "")

    def test_todos_e_parcial(self):
        files = [{"path": "a", "bytes": 1024},
                 {"path": "b", "bytes": 2048}]
        self.assertIn("2 arquivo(s)", selection_summary(files, []))
        self.assertIn("todos", selection_summary(files, []))
        self.assertIn("1 de 2 arquivo(s)", selection_summary(files, [2]))
        self.assertIn("2.0 KB", selection_summary(files, [2]))


if __name__ == "__main__":
    unittest.main()
