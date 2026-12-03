# -*- coding: utf-8 -*-
"""Gera o ícone do minidm (packaging/minidm.ico + .png) com PIL.

Sem assets no repositório: o ícone é desenhado por código (a mesma arte
de ``minidm/appicon.py``, usada pela janela e pela bandeja). Rodar uma
vez (ou no CI antes do PyInstaller):

    python packaging/make_icon.py

Desenho: seta de download (mão livre) dentro de um quadrado arredondado.
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))     # roda de qualquer cwd

from minidm.appicon import ICO_SIZES, draw   # noqa: E402

OUT_DIR = HERE


def main() -> None:
    png = os.path.join(OUT_DIR, "minidm.png")
    draw(256).save(png)
    ico = os.path.join(OUT_DIR, "minidm.ico")
    # multi-tamanho p/ Explorer, Alt-Tab, barra de tarefas e bandeja
    draw(256).save(ico, sizes=list(ICO_SIZES))
    print(f"ok: {png} + {ico}")


if __name__ == "__main__":
    main()
