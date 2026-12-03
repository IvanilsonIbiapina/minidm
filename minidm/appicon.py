# -*- coding: utf-8 -*-
"""Ícone do minidm — a mesma arte do `.exe`, desenhada por código (PIL).

O `.ico` publicado em ``packaging/minidm.ico`` é a fonte da verdade (vai
embutido no executável pelo PyInstaller **e** nos dados do bundle). Aqui
o mesmo desenho é gerado em memória para:

* **janela/barra de tarefas**: ``apply_window_icon(root)`` — no Windows
  usa ``wm iconbitmap -default`` com o `.ico` multi-tamanho (nítido em
  16…256 px e herdado pelos diálogos); nos outros SOs usa ``iconphoto``
  com PNGs gerados;
* **bandeja (ícones ocultos)**: ``ensure_ico()`` devolve um caminho de
  `.ico` em disco para o ``TrayIcon`` carregar via ``LoadImageW``.

Sem PIL (ou sem a pasta ``packaging``) tudo degrada para o ícone padrão
do sistema — nunca quebra.
"""

from __future__ import annotations

import io
import os
import sys
from typing import Optional

try:      # PIL é dependência da GUI (ícones/player); aqui é opcional
    from PIL import Image, ImageDraw
    _HAVE_PIL = True
except Exception:                                    # pragma: no cover
    _HAVE_PIL = False

ACCENT = (10, 123, 216, 255)      # azul do tema claro
WHITE = (255, 255, 255, 255)

# tamanhos exibidos pelo Windows (título, Alt+Tab, barra de tarefas, DPI 2x)
WINDOW_SIZES = (16, 24, 32, 48, 64)
ICO_SIZES = ((16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
             (128, 128), (256, 256))

ICO_NAME = "minidm.ico"


def draw(size: int) -> "Image.Image":
    """Ícone ``size``x``size``: quadrado arredondado + seta de download.

    Mesmo desenho de ``packaging/make_icon.py`` (mantido lá por
    compatibilidade: o script só chama esta função).
    """
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = max(1, size // 16)
    d.rounded_rectangle([m, m, size - m - 1, size - m - 1],
                        radius=size // 5, fill=ACCENT)
    # seta de download: haste + ponta
    w = max(2, size // 7)
    cx = size // 2
    top, tail = size // 5, int(size * 0.42)
    d.line([(cx, top), (cx, tail)], fill=WHITE, width=w)
    half = size // 4
    d.polygon([(cx, int(size * 0.78)), (cx - half, tail),
               (cx + half, tail)], fill=WHITE)
    # prato (bandeja) embaixo
    bw = size // 3
    d.line([(cx - bw, int(size * 0.82)), (cx + bw, int(size * 0.82))],
           fill=WHITE, width=w)
    return img


def png_bytes(size: int = 256) -> Optional[bytes]:
    """PNG RGBA do ícone, ou None sem PIL."""
    if not _HAVE_PIL:
        return None
    buf = io.BytesIO()
    draw(size).save(buf, format="PNG")
    return buf.getvalue()


def ico_bytes() -> Optional[bytes]:
    """ICO multi-tamanho (16…256) em memória, ou None sem PIL."""
    if not _HAVE_PIL:
        return None
    buf = io.BytesIO()
    draw(256).save(buf, format="ICO", sizes=list(ICO_SIZES))
    return buf.getvalue()


def _repo_root() -> str:
    """Raiz do projeto (``.../minidm``); no exe congelado, o bundle."""
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        return meipass
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def packaged_ico() -> Optional[str]:
    """Caminho do ``minidm.ico`` publicado (bundle/src), ou None."""
    for c in (os.path.join(_repo_root(), ICO_NAME),
              os.path.join(_repo_root(), "packaging", ICO_NAME)):
        if os.path.isfile(c):
            return os.path.normpath(c)
    return None


def ensure_ico(data_dir: str = "") -> Optional[str]:
    """Caminho de um ``.ico`` em disco para o Win32 (janela/bandeja).

    Ordem: o `.ico` publicado (embutido no exe como dado) → gerado por
    PIL em ``data_dir`` (cache; só reescreve se o tamanho mudou) → None.
    """
    src = packaged_ico()
    if src:
        return src
    data = ico_bytes()
    if not data:
        return None
    if not data_dir:
        try:
            from minidm.config import default_data_dir
            data_dir = default_data_dir()
        except Exception:                            # pragma: no cover
            data_dir = os.path.join(os.path.expanduser("~"), ".minidm")
    try:
        os.makedirs(data_dir, exist_ok=True)
        dest = os.path.abspath(os.path.join(data_dir, ICO_NAME))
        if os.path.isfile(dest) and os.path.getsize(dest) == len(data):
            return dest
        tmp = dest + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
        return dest
    except OSError:
        return None


def photo_images(master) -> list:
    """PhotoImages (16…64 px) para ``wm iconphoto``; [] sem PIL/Tk."""
    if not _HAVE_PIL or master is None:
        return []
    try:
        from PIL import ImageTk
    except Exception:                                # pragma: no cover
        return []
    out = []
    for size in WINDOW_SIZES:
        try:
            out.append(ImageTk.PhotoImage(draw(size), master=master))
        except Exception:                            # pragma: no cover
            return []
    return out


def apply_window_icon(root, data_dir: str = "") -> bool:
    """Põe o ícone na janela (barra de tarefas, Alt+Tab e diálogos).

    Windows: ``iconbitmap -default`` com o ICO multi-tamanho (herdado
    pelos Toplevel criados depois). Demais SOs (ou sem ICO): iconphoto
    com PNGs gerados. False = ficou o ícone padrão do Tk/sistema.
    """
    if os.name == "nt":
        ico = ensure_ico(data_dir)
        if ico:
            try:
                root.iconbitmap(default=ico)
                root._app_icon = ico       # segura a referência
                return True
            except Exception:
                pass
    photos = photo_images(root)
    if photos:
        try:
            root.iconphoto(True, *photos)
            root._app_icon_photos = photos  # GC do Tk: sem ref, some
            return True
        except Exception:
            pass
    return False
