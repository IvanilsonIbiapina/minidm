# -*- coding: utf-8 -*-
"""Ícone do app (minidm/appicon.py) + HICON da bandeja (minidm/tray.py).

Sem Tk de verdade: `PhotoImage` não existe sem display, então o caminho
`iconphoto` é testado com um root falso; o contrato do Windows
(`iconbitmap -default`) e o do `LoadImageW` são verificados com mocks.

Rodar:  python -m unittest discover -s tests -p "test_appicon.py"
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
import unittest
from unittest import mock

from minidm import appicon, tray


class TestDesenho(unittest.TestCase):
    def test_tamanhos(self):
        for size in (16, 32, 256):
            img = appicon.draw(size)
            self.assertEqual(img.size, (size, size))
            self.assertEqual(img.mode, "RGBA")
            # canto transparente (fundo arredondado) e miolo opaco
            self.assertEqual(img.getpixel((0, 0))[3], 0)
            self.assertEqual(img.getpixel((size // 2, size // 2))[3], 255)

    def test_png(self):
        data = appicon.png_bytes(64)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(struct.unpack(">II", data[16:24]), (64, 64))

    def test_ico_multitamanho(self):
        data = appicon.ico_bytes()
        self.assertEqual(data[:4], b"\x00\x00\x01\x00")     # ICO
        count = struct.unpack("<H", data[4:6])[0]
        self.assertEqual(count, len(appicon.ICO_SIZES))
        larguras = [data[6 + 16 * i] for i in range(count)]
        self.assertIn(16, larguras)
        self.assertIn(256 % 256, larguras)   # 256 vira 0 no campo de 1 byte


class TestCaminhoDoIco(unittest.TestCase):
    def test_ico_publicado_existe(self):
        p = appicon.packaged_ico()
        self.assertIsNotNone(p)
        self.assertTrue(p.endswith(".ico"))
        with open(p, "rb") as fh:
            self.assertEqual(fh.read(4), b"\x00\x00\x01\x00")

    def test_ensure_ico_prefere_o_publicado(self):
        self.assertEqual(appicon.ensure_ico("C:/nao/existe"),
                         appicon.packaged_ico())

    def test_ensure_ico_gera_e_reaproveita(self):
        tmp = tempfile.mkdtemp(prefix="minidm-ico-")
        try:
            with mock.patch.object(appicon, "packaged_ico", return_value=None):
                a = appicon.ensure_ico(tmp)
                self.assertEqual(a, os.path.join(tmp, "minidm.ico"))
                self.assertTrue(os.path.isfile(a))
                mtime = os.path.getmtime(a)
                b = appicon.ensure_ico(tmp)
                self.assertEqual(b, a)
                self.assertEqual(os.path.getmtime(b), mtime)   # não reescreve
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sem_pil_e_sem_ico_publicado(self):
        with mock.patch.object(appicon, "packaged_ico", return_value=None), \
                mock.patch.object(appicon, "_HAVE_PIL", False):
            self.assertIsNone(appicon.ensure_ico(""))


class TestIconeDaJanela(unittest.TestCase):
    def test_windows_usa_iconbitmap_default(self):
        root = mock.Mock()
        with mock.patch.object(appicon.os, "name", "nt"), \
                mock.patch.object(appicon, "ensure_ico",
                                  return_value="C:/ico/minidm.ico"):
            self.assertTrue(appicon.apply_window_icon(root, "C:/dados"))
        root.iconbitmap.assert_called_once_with(default="C:/ico/minidm.ico")
        self.assertEqual(root._app_icon, "C:/ico/minidm.ico")

    def test_se_iconbitmap_falhar_cai_no_iconphoto(self):
        root = mock.Mock()
        root.iconbitmap.side_effect = Exception("sem .ico")
        with mock.patch.object(appicon.os, "name", "nt"), \
                mock.patch.object(appicon, "ensure_ico",
                                  return_value="C:/ico/minidm.ico"), \
                mock.patch.object(appicon, "photo_images",
                                  return_value=["p16", "p32"]):
            self.assertTrue(appicon.apply_window_icon(root))
        root.iconphoto.assert_called_once_with(True, "p16", "p32")
        self.assertEqual(root._app_icon_photos, ["p16", "p32"])

    def test_fora_do_windows_usa_iconphoto(self):
        root = mock.Mock()
        with mock.patch.object(appicon.os, "name", "posix"), \
                mock.patch.object(appicon, "photo_images",
                                  return_value=["p16"]):
            self.assertTrue(appicon.apply_window_icon(root))
        root.iconbitmap.assert_not_called()
        root.iconphoto.assert_called_once_with(True, "p16")

    def test_sem_pil_nem_ico_nao_quebra(self):
        root = mock.Mock()
        with mock.patch.object(appicon.os, "name", "nt"), \
                mock.patch.object(appicon, "ensure_ico", return_value=None), \
                mock.patch.object(appicon, "photo_images", return_value=[]):
            self.assertFalse(appicon.apply_window_icon(root))
        root.iconphoto.assert_not_called()


class TestHiconDaBandeja(unittest.TestCase):
    def test_carrega_do_arquivo(self):
        tmp = tempfile.mkdtemp(prefix="minidm-hicon-")
        try:
            p = os.path.join(tmp, "minidm.ico")
            with open(p, "wb") as fh:
                fh.write(b"\x00\x00\x01\x00")
            user32 = mock.Mock()
            user32.LoadImageW.return_value = 12345
            self.assertEqual(tray.load_hicon(user32, p), 12345)
            args = user32.LoadImageW.call_args[0]
            self.assertEqual(args[1], p)
            self.assertEqual(args[2], tray.IMAGE_ICON)
            self.assertTrue(args[5] & tray.LR_LOADFROMFILE)
            self.assertTrue(args[5] & tray.LR_DEFAULTSIZE)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sem_arquivo_ou_erro(self):
        self.assertIsNone(tray.load_hicon(mock.Mock(), None))
        self.assertIsNone(tray.load_hicon(mock.Mock(), "C:/nao/existe.ico"))
        user32 = mock.Mock()
        user32.LoadImageW.side_effect = OSError("boom")
        with tempfile.NamedTemporaryFile(suffix=".ico") as fh:
            self.assertIsNone(tray.load_hicon(user32, fh.name))

    def test_bandeja_guarda_o_caminho(self):
        self.assertIsNone(tray.TrayIcon()._icon_path)
        self.assertEqual(tray.TrayIcon(icon_path="x.ico")._icon_path, "x.ico")


if __name__ == "__main__":
    unittest.main()
