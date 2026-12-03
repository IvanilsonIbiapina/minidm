# -*- mode: python ; coding: utf-8 -*-
"""Spec do PyInstaller — UM executável (onefile): CLI + GUI no mesmo .exe.

Rodar da raiz do projeto:

    pyinstaller packaging/minidm.spec --noconfirm

Saída em `dist/`:
    minidm(.exe)   arquivo único (sem pasta `_internal`)

Comportamento:
* sem argumentos (duplo clique) -> abre a GUI (`cli.main` -> `cmd_gui`);
* com subcomando (`add`, `list`, `deps`, `gui`…) -> CLI normal;
* `console=True` porque o CLI precisa de stdout/stderr. Ao abrir a GUI
  por duplo clique, `cli._hide_console_if_own()` esconde o console —
  mas NÃO mexe quando o exe foi chamado de um cmd/PowerShell (console
  compartilhado com o shell do usuário).

Notas:
* onefile extrai o bundle p/ `%TEMP%/_MEIxxxx` no start: inicia alguns
  segundos mais devagar que o onedir antigo, em troca de um único
  arquivo (pedido do usuário);
* `minidm.ytdlp` embute o **yt-dlp** (licença dual Unlicense/GPLv2 —
  pacote deles incluído, código não copiado; a CLI roda in-process no
  `.exe` congelado). O **ffmpeg** continua EXTERNO (LGPL/GPL e grande
  demais); sem ele seguem arquivos diretos e formatos progressivos;
* tkinterdnd2 é opcional: se ausente, a GUI cai em Ctrl+V (mesmo parsing).
"""

import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# pacote inteiro + submódulos importados dinamicamente (try/except)
hidden = collect_submodules("minidm")

# PIL (ícones/player), paramiko (SFTP) e yt-dlp (extração de páginas)
# são importados sob demanda
for extra in ("PIL", "paramiko", "yt_dlp"):
    try:
        hidden += collect_submodules(extra)
    except Exception:
        pass

# dados do yt-dlp (solver JS do YouTube em
# yt_dlp/extractor/youtube/jsc/_builtin/vendor/*.js)
try:
    ytdlp_datas = collect_data_files("yt_dlp")
except Exception:
    ytdlp_datas = []

block_cipher = None
ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))          # noqa: F821
ICON = os.path.join(ROOT, "packaging", "minidm.ico")

# yt-dlp EMBUTIDO (frente 3): `minidm.ytdlp` faz `import yt_dlp` como
# último fallback e, no .exe congelado, roda a CLI in-process. O
# youtube_dl (progenitor antigo) continua de fora.
#
# numpy (26 MB: numpy + numpy.libs/OpenBLAS) também fica de fora: nenhum
# código do minidm importa numpy; quem o puxa é o grafo do PyInstaller
# (hook-numpy roda só porque ele aparece), e o PIL já o trata como opcional
# (hook-PIL.ImageFilter o exclui). Só pesava o bundle.
EXCLUDES = [
    "youtube_dl",
    "numpy",
    "numpy.typing",
    "tkinter.test",
    "test",
    "unittest",
]

# dados: browser_ext/ p/ a extensão do navegador servida pela API local;
# webui/ p/ a UI web (página do APK e controle remoto no navegador);
# minidm.ico p/ a janela e a bandeja carregarem o ícone do app (o mesmo
# embutido no .exe pelo `icon=ICON` abaixo)
datas = [
    (os.path.join(ROOT, "browser_ext"),
     "browser_ext"),
    (os.path.join(ROOT, "webui"),
     "webui"),
    (ICON, "."),
    (os.path.join(ROOT, "packaging", "minidm.png"), "."),
] + ytdlp_datas

analysis = Analysis(
    [os.path.join(ROOT, "minidm", "cli.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(analysis.pure, analysis.zipped_data, cipher=block_cipher)  # noqa: F821

# onefile: binários/dados vão DENTRO do exe (sem COLLECT)
exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.zipfiles,
    analysis.datas,
    [],
    name="minidm",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,           # CLI precisa de stdout; a GUI esconde o console
    icon=ICON if os.path.exists(ICON) else None,
    version=None,
)
