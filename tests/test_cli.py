# -*- coding: utf-8 -*-
"""CLI: duplo clique (sem argumentos) abre a GUI — comportamento de programa.

O `minidm.exe` sem subcomando morria no argparse ("the following
arguments are required: cmd"): a janela do console abria, mostrava o
erro e fechava — dava a impressão de que o programa "não abriu". Agora
`minidm` sem args cai na interface, como o IDM.

Rodar:  python -m unittest discover -s tests -p "test_cli.py" -v
"""

from __future__ import annotations

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from minidm import cli


class TestSemArgs(unittest.TestCase):
    def test_vazio_abre_a_gui(self):
        with mock.patch.object(cli, "cmd_gui", return_value=0) as g:
            self.assertEqual(cli.main([]), 0)
        g.assert_called_once()

    def test_version_nao_vai_para_gui(self):
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
            cli.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("minidm", buf.getvalue())

    def test_subcomando_invalido_continua_sendo_erro(self):
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(cli, "cmd_gui") as g, \
                self.assertRaises(SystemExit) as ctx:
            cli.main(["comando-que-nao-existe"])
        self.assertEqual(ctx.exception.code, 2)
        g.assert_not_called()
        self.assertIn("invalid choice", err.getvalue())

    def test_subcomando_valido_nao_vai_para_gui(self):
        with mock.patch.object(cli, "cmd_gui") as g, \
                mock.patch.object(cli, "build_parser") as bp:
            bp.return_value.parse_args.side_effect = SystemExit(0)
            with self.assertRaises(SystemExit):
                cli.main(["list"])
        g.assert_not_called()


class TestCategoriaTorrents(unittest.TestCase):
    """Magnet/.torrent sem --category cai na pasta Torrents (como o IDM
    separa Vídeos/Músicas: torrents têm pasta própria)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minidm-cli-tor-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        from minidm.config import AppConfig

        cfg = AppConfig(data_dir=self.tmp)
        cfg.download_base = self.tmp      # categorias dentro do tmp
        self.enterContext(mock.patch.object(cli, "_cfg", return_value=cfg))

    def test_magnet_vai_pra_pasta_torrents(self):
        from minidm.store import TaskStore

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["add", "magnet:?xt=urn:btih:" + "d" * 40])
        self.assertEqual(code, 0)
        tasks = TaskStore(self.tmp).all()
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t.kind, "torrent")
        self.assertEqual(t.category, "Torrents")
        dest = os.path.normpath(t.dest_dir)
        self.assertEqual(os.path.basename(dest), "Torrents")
        self.assertEqual(os.path.dirname(dest), os.path.normpath(self.tmp))
        self.assertTrue(os.path.isdir(dest))


if __name__ == "__main__":
    unittest.main()
