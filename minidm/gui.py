"""Interface gráfica do minidm (tkinter — padrão do Python, sem dependências).

Roda o scheduler **no mesmo processo** (funciona com duplo clique, sem
terminal), com clipboard e API local **ligada por padrão**.

Recursos de interface:
* tema claro/escuro (`theme.py`, botão na toolbar, persiste na config);
* menu de contexto (botão direito), atalhos de teclado e busca na lista;
* **hover na fila**: a linha sob o cursor ganha realce (seleção vence);
* **arrastar e soltar** URLs na janela (tkinterdnd2, opcional) ou
  colar com Ctrl+V — mesmo parsing (`minidm.dnd`);
* **fila por arrasto**: arrumar as linhas reordena quem é o próximo
  (`store.reorder` + `queue_pos`); ↑/↓ no menu de contexto também;
* ícones gerados em tempo de execução (PIL, `minidm.icons`);
* **ícone do app** (`minidm.appicon`): barra de tarefas/Alt+Tab e
  diálogos herdando o `.ico` multi-tamanho (`wm iconbitmap -default`) e
  a bandeja/ícones ocultos com o mesmo desenho;
* **painel lateral de detalhes** (estilo IDM): campos da tarefa
  selecionada + gráfico da velocidade total, com largura arrastável;
* **layout persistido**: geometria da janela, painel visível/oculto e
  largura do painel sobrevivem ao fechar (`gui_geometry`, `gui_panel`,
  `gui_panel_width`);
* **torrent**: botão direito → *Arquivos do torrent…* escolhe o que
  baixar (`select-file` do aria2); magnet espera os metadados;
* detalhes ao vivo (atualizam enquanto abertos), toasts de conclusão e
  tela de boas-vindas na primeira execução.

Regras de threading:
* só a thread principal toca no tkinter;
* workers do scheduler publicam eventos numa fila (`queue.Queue`);
* a UI drena a fila e atualiza a árvore num `after()` periódico.
"""

from __future__ import annotations

import os
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from minidm import __version__, clipboard as clipboard_mod
from minidm import theme as theme_mod
from minidm.appicon import apply_window_icon, ensure_ico
from minidm.config import AppConfig
from minidm.dashboard import eta, eta_seconds, human
from minidm.dnd import bind_drop, urls_from_clipboard, urls_from_drop
from minidm.meta import Task, TaskState
from minidm.remote import auto_delegate, filename_from
from minidm.scheduler import Scheduler
from minidm.store import TaskStore
from minidm.tray import TrayIcon

# DnD nativo do sistema de arquivos: opcional (tkinterdnd2). Sem ele a
# GUI funciona igual, só perde "soltar arquivo" (Ctrl+V faz o mesmo).
try:
    from tkinterdnd2 import TkinterDnD

    _Root = TkinterDnD.Tk
except Exception:                                # pragma: no cover
    _Root = tk.Tk

REFRESH_MS = 500

# cores de estado no tema CLARO — só pintam entre `_build_table` e
# `_apply_theme` (depois `state_colors(pal)` manda); vêm da paleta p/ o
# primeiro paint nunca reprovar no contraste
STATE_COLOR = {
    TaskState.QUEUED: "#666666",
    TaskState.DOWNLOADING: theme_mod.LIGHT.accent,
    TaskState.PAUSED: theme_mod.LIGHT.warn,
    TaskState.DONE: theme_mod.LIGHT.success,
    TaskState.ERROR: theme_mod.LIGHT.error,
}

STATE_PT = {
    TaskState.QUEUED: "na fila",
    TaskState.DOWNLOADING: "baixando",
    TaskState.PAUSED: "pausado",
    TaskState.DONE: "concluído",
    TaskState.ERROR: "erro",
}

STATE_TAG = {
    TaskState.DOWNLOADING: "down",
    TaskState.PAUSED: "paused",
    TaskState.DONE: "done",
    TaskState.ERROR: "error",
}

# tags de listra do Treeview (a linha em hover troca a listra pelo realce)
STRIPE_TAGS = ("odd", "even", "hover-odd", "hover-even")


def progress_bar(progress: float, width: int = 20) -> str:
    """Barra em blocos Unicode (tkinter é UTF-16: renderiza em qualquer SO).

    Bloco cheio = feito; vazio = falta. Corta em [0, 1] p/ não estourar
    com valores estranhos (ytdlp reporta ~100% antes do mux).
    """
    p = 0.0 if progress is None or progress != progress else progress
    p = max(0.0, min(1.0, p))
    filled = int(round(p * width))
    return "█" * filled + "░" * (width - filled)


# chave de ordenação por coluna (clique no cabeçalho) — pura, p/ testar
SORT_KEYS = {
    "id": lambda r: r["id"],
    "arquivo": lambda r: (r.get("filename") or "").lower(),
    "estado": lambda r: str(r["state"]),
    "badge": lambda r: kind_badge(r).lower(),
    "barra": lambda r: r.get("progress") or 0.0,
    "pct": lambda r: r.get("progress") or 0.0,
    "recebido": lambda r: r.get("received") or 0,
    "vel": lambda r: r.get("speed") or 0.0,
    "eta": lambda r: eta_seconds(r.get("received") or 0, r.get("total"),
                                 r.get("speed") or 0.0),
    "segs": lambda r: r.get("segments_done") or 0,
    "perfil": lambda r: (r.get("profile") or "").lower(),
}


def sort_rows(rows: list[dict], col: str, asc: bool = True) -> list[dict]:
    """Ordena as linhas do snapshot pela coluna `col`.

    ETA é o único que não pode ter `None` na comparação (tarefa sem
    estimativa) — ele vai pro fim em qualquer sentido da ordenação.
    """
    key = SORT_KEYS.get(col)
    if key is None:
        return rows
    if col == "eta":
        # sem estimativa (parado/sem tamanho) -> sempre no fim
        real = [r for r in rows if key(r) is not None]
        pending = [r for r in rows if key(r) is None]
        real.sort(key=key, reverse=not asc)
        return real + pending
    return sorted(rows, key=key, reverse=not asc)


def state_colors(pal) -> dict:
    """Cores de estado no tema atual (tags da lista, detalhes, toasts)."""
    return {
        TaskState.QUEUED: pal.text_dim,
        TaskState.DOWNLOADING: pal.accent_dark,
        TaskState.PAUSED: pal.warn,
        TaskState.DONE: pal.success,
        TaskState.ERROR: pal.error,
    }


# --------------------------------------------------------- layout / painel
# Geometria salva ("1080x620+120+80"), largura do painel de detalhes e
# histórico do gráfico de velocidade. Tudo puro — testável sem janela.
GEOMETRY_RE = re.compile(
    r"^(?P<w>\d{3,5})x(?P<h>\d{3,5})"
    r"(?:(?P<x>[+-]\d{1,5})(?P<y>[+-]\d{1,5}))?$")

MIN_W, MIN_H = 860, 440            # o minsize() da janela
PANEL_MIN_W, PANEL_MAX_W = 240, 620
PANEL_DEFAULT_W = 320
GRAPH_POINTS = 120                 # ~1 min de amostras (500 ms cada)
DETAIL_ROWS = 14                  # linhas rótulo/valor do painel


def clamp_panel_width(width) -> int:
    """Largura do painel dentro dos limites (entrada estranha = padrão)."""
    try:
        w = int(width)
    except (TypeError, ValueError):
        return PANEL_DEFAULT_W
    return max(PANEL_MIN_W, min(PANEL_MAX_W, w))


def normalize_geometry(geo: str) -> str:
    """Valida a geometria salva; "" = usa o tamanho padrão.

    Só aceita ``LxA`` ou ``LxA±X±Y`` com tamanho mínimo da janela — uma
    config editada à mão (ou de outra versão) nunca deixa a janela
    minuscula/invisível.
    """
    m = GEOMETRY_RE.match((geo or "").strip())
    if not m:
        return ""
    w, h = int(m.group("w")), int(m.group("h"))
    if w < MIN_W or h < MIN_H or w > 10000 or h > 10000:
        return ""
    if m.group("x") is None or m.group("y") is None:
        return f"{w}x{h}"
    return f"{w}x{h}{m.group('x')}{m.group('y')}"


def clamp_geometry(geo: str, screen_w: int, screen_h: int) -> str:
    """Traz a janela salva para dentro da tela atual.

    Sem isso, salvar em um monitor externo e abrir sem ele deixaria a
    janela fora da área visível (bug clássico de app com geometria).
    """
    g = normalize_geometry(geo)
    if not g:
        return ""
    m = GEOMETRY_RE.match(g)
    w, h = int(m.group("w")), int(m.group("h"))
    sw = max(int(screen_w or 0), MIN_W)
    sh = max(int(screen_h or 0), MIN_H)
    w, h = min(w, sw), min(h, sh)
    if m.group("x") is None or m.group("y") is None:
        return f"{w}x{h}"
    x = max(0, min(int(m.group("x")), sw - w))
    y = max(0, min(int(m.group("y")), sh - h))
    return f"{w}x{h}+{x}+{y}"


class SpeedHistory:
    """Velocidade total a cada refresh — série curta p/ o gráfico."""

    def __init__(self, size: int = GRAPH_POINTS):
        self.size = max(2, int(size))
        self._values: list[float] = []

    def push(self, bps) -> None:
        try:
            v = float(bps or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if v != v or v < 0:      # NaN/negativo não desenham nada
            v = 0.0
        self._values.append(v)
        excesso = len(self._values) - self.size
        if excesso > 0:
            del self._values[:excesso]

    def values(self) -> list[float]:
        return list(self._values)

    def peak(self) -> float:
        return max(self._values) if self._values else 0.0

    def clear(self) -> None:
        self._values.clear()


def selection_summary(files, select) -> str:
    """Resumo da seleção do torrent ("2 de 5 arquivo(s) — 1.2 GB")."""
    arquivos = list(files or [])
    if not arquivos:
        return ""
    from minidm.torrent import normalize_select, selected_bytes

    sel = normalize_select(select)
    total = selected_bytes(arquivos, sel)
    if not sel:
        marca = f"{len(arquivos)} arquivo(s) — todos"
    else:
        escolhidos = sum(1 for i in range(1, len(arquivos) + 1)
                         if i in set(sel))
        marca = f"{escolhidos} de {len(arquivos)} arquivo(s)"
    return f"{marca} — {human(total)}" if total else marca


def detail_rows(row: dict | None) -> list[tuple[str, str]]:
    """Campos do painel lateral (ordem fixa; vazios são omitidos)."""
    if not row:
        return []
    out: list[tuple[str, str]] = []

    def add(label: str, value) -> None:
        if value is None:
            return
        s = str(value).strip()
        if s:
            out.append((label, s))

    add("Arquivo", row.get("filename"))
    state = STATE_PT.get(row.get("state"), row.get("state") or "")
    if row.get("state") == TaskState.DOWNLOADING and row.get("live"):
        state = "ao vivo"
    add("Estado", state)
    total = row.get("total") or 0
    recv = row.get("received") or 0
    if total:
        add("Progresso", f"{float(row.get('progress') or 0.0) * 100:.1f}% — "
                         f"{human(recv)} de {human(total)}")
    elif recv:
        add("Progresso", f"{human(recv)} (tamanho desconhecido)")
    speed = float(row.get("speed") or 0.0)
    if speed:
        add("Velocidade", f"{human(int(speed))}/s")
    if speed and total:
        add("Restante", eta(recv, total, speed))
    add("Tipo", kind_badge(row))
    add("Categoria", row.get("effective_category") or row.get("category"))
    add("Perfil", row.get("profile"))
    add("Pasta", row.get("dest_dir"))
    origem = row.get("origin_url") or ""
    add("Página", origem if origem and origem != row.get("url") else "")
    add("URL", row.get("url"))
    if row.get("segments_total"):
        add("Segmentos", f"{row.get('segments_done', 0)}/"
                         f"{row['segments_total']}")
    files = row.get("files") or []
    if files:
        nomes = ", ".join(str(f.get("path") or "?") for f in files[:4])
        extra = f" (+{len(files) - 4})" if len(files) > 4 else ""
        resumo = selection_summary(files, row.get("select"))
        add("Torrent", f"{resumo}: {nomes}{extra}" if resumo
            else f"{len(files)} arquivo(s): {nomes}{extra}")
    created = row.get("created_at")
    if created:
        add("Criado", time.strftime("%d/%m/%Y %H:%M",
                                    time.localtime(created)))
    sha = row.get("sha256") or ""
    add("SHA-256", (sha[:32] + "…") if len(sha) > 32 else sha)
    add("Publicado", row.get("published_path"))
    add("Aviso", row.get("warn"))
    add("Erro", row.get("error"))
    return out


class MinidmApp(_Root):
    def __init__(self):
        super().__init__()
        self.title(f"minidm {__version__} — gerenciador de downloads")
        self.geometry("1080x620")
        self.minsize(860, 440)

        self.config_app = AppConfig.load()
        self.pal = theme_mod.resolve(self.config_app.theme)
        # ícone do app na janela/barra de tarefas (a bandeja reaproveita
        # o mesmo .ico em setup_tray)
        apply_window_icon(self, self.config_app.data_dir)
        # layout salvo (estilo IDM): tamanho/posição da janela + painel
        geo = clamp_geometry(getattr(self.config_app, "gui_geometry", ""),
                             self.winfo_screenwidth(),
                             self.winfo_screenheight())
        if geo:
            self.geometry(geo)
        self._panel_visible = bool(getattr(self.config_app, "gui_panel", True))
        self._panel_width = clamp_panel_width(
            getattr(self.config_app, "gui_panel_width", PANEL_DEFAULT_W))
        self._speed_hist = SpeedHistory()
        self._panel_rows: list[dict] = []
        self.store = TaskStore(self.config_app.data_dir)
        self.events: queue.Queue = queue.Queue()
        self._last_dir = self.config_app.data_dir
        self._api_server = None
        self._clipboard_stop = threading.Event()
        self._clipboard_on = False
        self._filter_category = ""      # "" = Todas (sidebar)
        self._search = ""               # busca na lista (Ctrl+F)
        self._rows_by_id: dict[str, dict] = {}   # cache p/ seleção pós-refresh
        self._speed_smooth: dict[str, float] = {}  # p/ ETA não dançar
        self._drag_iid: str | None = None   # linha pressionada (arrasto)
        self._drag_moved = False
        self._hover_iid: str | None = None  # linha sob o cursor (hover)
        self._toasts: list[tk.Toplevel] = []
        self._timers: set[str] = set()      # `after` p/ cancelar ao fechar
        self._tray: TrayIcon | None = None  # bandeja (frente 2, Windows)

        self.sched = Scheduler(self.store, self.config_app,
                               on_event=self._on_event)
        self.sched.start()

        # snapshot em THREAD (responsividade): o store.refresh() do
        # snapshot trava em lock de arquivo/disco — na thread da UI a
        # janela congelava (feedback "o PC deve ser responsivo"). A
        # produtora publica a mais nova numa fila de 1; a UI só
        # renderiza o cache (nunca bloqueia no lock da fila).
        self._snap_q: queue.Queue = queue.Queue(maxsize=1)
        self._snap_last: list[dict] = []
        self._snap_err = ""
        self._snap_stop = threading.Event()
        self._snap_wake = threading.Event()
        threading.Thread(target=self._snapshot_loop, daemon=True).start()

        self._build_styles()
        self._build_sidebar()
        self._build_toolbar()
        self._build_table()
        self._build_statusbar()
        self._build_menu()
        self._build_context_menu()
        self._bind_shortcuts()
        self._apply_theme()          # tema depois de todos os widgets
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # DnD do sistema de arquivos (opcional): soltar URLs/atalhos .url
        # na janela adiciona direto; sem tkinterdnd2, Ctrl+V faz o mesmo.
        self._dnd_ok = bind_drop(self, self, self._on_drop)

        # API local ligada por padrão (config `api_enabled`): a extensão do
        # navegador funciona logo ao abrir, sem clicar em nada.
        if self.var_api.get():
            try:
                self._start_api()
            except OSError as e:
                # outro minidm/daemon já serve a porta — GUI segue normal
                self.var_api.set(False)
                self._status(f"API já ativa em outro processo (porta "
                             f"{self.config_app.api_port}): {e}")
        self._update_toolbar_state()

        # primeira execução: dicas rápidas (uma vez; config onboarding_done)
        # e, na sequência, a oferta de instalar a extensão do navegador
        # (uma vez; config ext_setup_done) — sempre com consentimento.
        if not getattr(self.config_app, "onboarding_done", False):
            self._schedule(350, self._dlg_welcome)
        elif not getattr(self.config_app, "ext_setup_done", False):
            self._schedule(350, self._maybe_ext_first_run)

        self._tick()
        self._snap_wake.set()       # primeira snapshot já (a UI não fica
        #                            vazia esperando o primeiro ciclo)
        self._refresh()
        # popula a lista assim que a produtora publicar (~150 ms)
        self._schedule(150, self._refresh_now)

    # ------------------------------------------------------------------ UI
    def _build_styles(self):
        self._style = ttk.Style(self)

    def _apply_theme(self, save: bool = False):
        """(Re)aplica o tema atual em toda a janela — claro <-> escuro.

        Pode ser chamada antes de todos os widgets existirem (só a parte
        de style roda; tags/fundos entram quando os widgets existem).
        """
        pal = self.pal
        style = self._style
        base = "clam" if pal.name == "dark" else "vista"
        try:
            style.theme_use(base)
        except tk.TclError:
            try:
                style.theme_use("clam")
            except tk.TclError:
                pass

        # janela/fundos (ttk usam style; tk puros usam bg direto)
        self.configure(bg=pal.window)
        style.configure("TFrame", background=pal.frame)
        style.configure("TLabel", font=("Segoe UI", 10),
                        background=pal.frame, foreground=pal.text)
        style.configure("Dim.TLabel", foreground=pal.text_dim)
        style.configure("Status.TLabel", font=("Segoe UI", 9),
                        foreground=pal.text_dim, background=pal.frame)
        style.configure("TButton", font=("Segoe UI", 10), padding=(10, 6),
                        foreground=pal.text)
        if pal.name == "dark":
            # tema escuro: sem fundo explícito o botão fica invisível
            style.configure("TButton", background=pal.surface)
            style.map("TButton",
                      background=[("active", pal.accent),
                                  ("disabled", pal.frame)],
                      foreground=[("disabled", pal.text_dim)])
        else:
            style.map("TButton",
                      foreground=[("disabled", pal.text_dim)])
        style.configure("TCheckbutton", background=pal.frame,
                        foreground=pal.text)
        style.configure("TSeparator", background=pal.border)

        # lista (Treeview): fundo de campo + cabeçalho + linhas
        style.configure("Treeview", rowheight=26, font=("Segoe UI", 10),
                        background=pal.surface, fieldbackground=pal.surface,
                        foreground=pal.text)
        style.map("Treeview",
                  background=[("selected", pal.select_bg)],
                  foreground=[("selected", pal.text)])
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"),
                        background=pal.heading_bg, foreground=pal.heading_fg,
                        relief="flat")

        # barra de progresso (agregada) com as cores do tema
        style.configure("TProgressbar", troughcolor=pal.progress_trough,
                        background=pal.accent, bordercolor=pal.border,
                        lightcolor=pal.accent, darkcolor=pal.accent)

        # ---- daqui pra baixo dependem dos widgets (guardados)
        if hasattr(self, "tree"):
            colors = state_colors(pal)
            self.tree.tag_configure("odd", background=pal.row_odd,
                                    foreground=pal.text)
            self.tree.tag_configure("even", background=pal.row_even,
                                    foreground=pal.text)
            # hover: só o fundo (o texto continua vindo da listra/estado,
            # e a linha selecionada não recebe o realce — seleção vence)
            self.tree.tag_configure("hover-odd",
                                    background=pal.hover_odd)
            self.tree.tag_configure("hover-even",
                                    background=pal.hover_even)
            for st, tag in STATE_TAG.items():
                self.tree.tag_configure(tag, foreground=colors[st])
        if hasattr(self, "_cat_list"):
            self._cat_list.configure(bg=pal.list_bg, fg=pal.list_fg,
                                     selectbackground=pal.select_bg,
                                     selectforeground=pal.text,
                                     highlightthickness=0)
        if hasattr(self, "_lbl_speed"):
            self._lbl_speed.configure(foreground=pal.accent_dark)
            self._lbl_eta.configure(foreground=pal.warn)
        if hasattr(self, "_search_entry"):
            self._search_entry.configure(bg=pal.entry_bg, fg=pal.entry_fg,
                                         insertbackground=pal.text)
        if hasattr(self, "_panel"):
            self._apply_panel_theme()
        self._refresh_icons()
        if save:
            try:
                self.config_app.save()
            except OSError:
                pass

    def _toggle_theme(self):
        """Botão da toolbar: alterna claro/escuro e persiste."""
        self.config_app.theme = theme_mod.next_theme(self.config_app.theme)
        self.pal = theme_mod.resolve(self.config_app.theme)
        self._apply_theme(save=True)
        self._status(f"Tema {'escuro' if self.pal.name == 'dark' else 'claro'}.")

    def _refresh_icons(self):
        """(Re)gera os ícones dos botões na cor do tema (PIL)."""
        from minidm.icons import toolbar_icon

        for btn, name in getattr(self, "_icon_btns", []):
            img = toolbar_icon(name, self, self.pal)
            if img is not None:
                btn.configure(image=img, compound="left")
                btn._icon = img       # segura a referência p/ o GC do tk
            else:
                btn.configure(image="", compound="none")

    def _build_toolbar(self):
        bar = ttk.Frame(self, padding=(8, 8, 8, 6))
        bar.pack(fill="x")

        self._icon_btns = []          # (botão, glyph) p/ regenerar no tema
        def icon_btn(parent, text, glyph, cmd, side="left", padx=4):
            b = ttk.Button(parent, text=text, command=cmd)
            b.pack(side=side, padx=padx)
            self._icon_btns.append((b, glyph))
            return b

        icon_btn(bar, "+ Adicionar URL", "add", self._dlg_add,
                 padx=(0, 4))
        self.btn_start = icon_btn(bar, "Iniciar", "start", self._do_start)
        self.btn_pause = icon_btn(bar, "Pausar", "pause", self._do_pause)
        self.btn_remove = icon_btn(bar, "Remover", "remove", self._do_remove)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y",
                                                   padx=10)

        self.btn_preview = icon_btn(bar, "▶ Visualizar", "eye",
                                    self._dlg_preview, padx=(0, 4))
        self.btn_details = icon_btn(bar, "Propriedades", "gear",
                                    self._dlg_details)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y",
                                                   padx=10)

        self.var_clip = tk.BooleanVar(value=self._clipboard_on)
        ttk.Checkbutton(bar, text="Área de transferência",
                        variable=self.var_clip,
                        command=self._toggle_clipboard).pack(side="left", padx=4)

        # API do navegador: LIGADA por padrão (config `api_enabled`) — a
        # extensão captura vídeos assim que a GUI abre, sem marcar nada.
        self.var_api = tk.BooleanVar(value=bool(self.config_app.api_enabled))
        ttk.Checkbutton(bar, text="API do navegador",
                        variable=self.var_api,
                        command=self._toggle_api).pack(side="left", padx=4)

        # tema claro/escuro (persiste em `theme`)
        ttk.Button(bar, text="Tema", command=self._toggle_theme
                   ).pack(side="right", padx=(6, 0))

        ttk.Button(bar, text="Configurações…", command=self._dlg_settings
                   ).pack(side="right")
        ttk.Button(bar, text="Abrir pasta", command=self._open_folder
                   ).pack(side="right", padx=6)

    def _build_table(self):
        # corpo: lista (esquerda) + painel de detalhes (direita, opcional)
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=8)
        self._body = body

        frame = ttk.Frame(body)
        frame.pack(side="left", fill="both", expand=True)

        cols = ("id", "arquivo", "estado", "badge", "barra", "pct", "recebido",
                "vel", "eta", "segs", "perfil")
        self.tree = ttk.Treeview(frame, columns=cols, show="headings",
                                 selectmode="extended")
        heads = {
            "id": ("ID", 80, "center"),
            "arquivo": ("Arquivo", 300, "w"),
            "estado": ("Estado", 96, "center"),
            "badge": ("Tipo", 84, "center"),
            "barra": ("Progresso", 200, "w"),
            "pct": ("%", 52, "e"),
            "recebido": ("Recebido", 92, "e"),
            "vel": ("Velocidade", 96, "e"),
            "eta": ("ETA", 72, "e"),
            "segs": ("Segs", 56, "center"),
            "perfil": ("Perfil", 84, "center"),
        }
        for c, (txt, w, anchor) in heads.items():
            # ordenação por clique no cabeçalho (estilo IDM/Explorer)
            self.tree.heading(c, text=txt, command=lambda col=c:
                              self._sort_by(col))
            self.tree.column(c, width=w, anchor=anchor,
                             stretch=(c == "arquivo"))
        # linhas listradas + estados: a UI "anda" sem depender do texto
        self.tree.tag_configure("done", foreground=STATE_COLOR[TaskState.DONE])
        self.tree.tag_configure("error", foreground=STATE_COLOR[TaskState.ERROR])
        self.tree.tag_configure("down", foreground=STATE_COLOR[TaskState.DOWNLOADING])
        self.tree.tag_configure("paused", foreground=STATE_COLOR[TaskState.PAUSED])
        self.tree.tag_configure("odd", background="#f2f5f9")
        self.tree.tag_configure("even", background="#ffffff")
        self._sort_col = ""          # "" = ordem natural (fila)
        self._sort_asc = True

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.tree.bind("<Double-1>", self._dlg_details)
        self.tree.bind("<Delete>", lambda e: self._do_remove())
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        # hover da linha: realce ao passar o mouse (seleção vence)
        self.tree.bind("<Motion>", self._on_row_hover, add="+")
        self.tree.bind("<Leave>", self._on_row_leave, add="+")
        self._bind_row_drag()     # arrastar linhas reordena a fila
        self._build_panel(body)

    # ------------------------------------------------- painel/detalhes (IDM)
    def _build_panel(self, parent):
        """Painel lateral: gráfico de velocidade + campos da tarefa.

        Estilo IDM: a lista continua mandando; o painel mostra a tarefa
        selecionada (atualiza no mesmo ciclo do refresh) e um gráfico da
        velocidade TOTAL da fila. A largura e a visibilidade persistem na
        config (`gui_panel`, `gui_panel_width`).
        """
        pal = self.pal
        # alça de 5 px entre a lista e o painel: arrastar muda a largura
        self._handle = tk.Frame(parent, width=5, cursor="sb_h_double_arrow",
                                bg=pal.frame)
        self._handle.bind("<B1-Motion>", self._on_panel_drag)
        self._handle.bind("<ButtonRelease-1>", self._on_panel_drag_end)

        self._panel = tk.Frame(parent, width=self._panel_width,
                               bg=pal.frame, highlightthickness=0)
        # width fixa: o conteúdo (texto que quebra) não pode mandar
        self._panel.pack_propagate(False)

        head = tk.Frame(self._panel, bg=pal.frame)
        head.pack(fill="x", padx=10, pady=(8, 2))
        self._panel_title = tk.Label(head, text="Detalhes", bg=pal.frame,
                                     fg=pal.text,
                                     font=("Segoe UI", 10, "bold"))
        self._panel_title.pack(side="left")

        # gráfico da velocidade total (últimos ~60 s) — "sismógrafo" do IDM
        self._graph = tk.Canvas(self._panel, height=64, bg=pal.surface,
                                highlightthickness=1,
                                highlightbackground=pal.border)
        self._graph.pack(fill="x", padx=10, pady=(4, 8))
        self._graph.bind("<Configure>", lambda e: self._draw_speed_graph())

        box = tk.Frame(self._panel, bg=pal.frame)
        box.pack(fill="both", expand=True, padx=10)
        self._detail_box = box
        self._detail_rows: list[tuple[tk.Label, tk.Label]] = []
        for i in range(DETAIL_ROWS):
            lbl = tk.Label(box, text="", anchor="w", bg=pal.frame,
                           fg=pal.text_dim, font=("Segoe UI", 8))
            val = tk.Label(box, text="", anchor="w", justify="left",
                           bg=pal.frame, fg=pal.text,
                           font=("Segoe UI", 9),
                           wraplength=self._wrap_len())
            lbl.grid(row=i, column=0, sticky="nw", padx=(0, 6))
            val.grid(row=i, column=1, sticky="nw", pady=(0, 3))
            self._detail_rows.append((lbl, val))
        box.columnconfigure(1, weight=1)

        self._panel_hint = tk.Label(
            self._panel, text="Selecione uma tarefa", anchor="w",
            bg=pal.frame, fg=pal.text_dim, font=("Segoe UI", 9))
        self._panel_hint.pack(side="bottom", anchor="w", padx=10,
                              pady=(0, 8))

        if self._panel_visible:
            self._pack_panel()

    def _wrap_len(self) -> int:
        """Largura p/ quebrar o texto do painel (acompanha a alça)."""
        return max(120, int(self._panel_width) - 110)

    def _pack_panel(self):
        self._handle.pack(side="right", fill="y", padx=(6, 0))
        self._panel.pack(side="right", fill="y")

    def _on_panel_drag(self, event):
        try:
            right = self._body.winfo_rootx() + self._body.winfo_width()
        except tk.TclError:
            return
        w = clamp_panel_width(right - event.x_root)
        if w == self._panel_width:
            return
        self._panel_width = w
        self._panel.configure(width=w)
        for _lbl, val in getattr(self, "_detail_rows", []):
            val.configure(wraplength=self._wrap_len())
        self._draw_speed_graph()

    def _on_panel_drag_end(self, _event=None):
        self.config_app.gui_panel_width = int(self._panel_width)
        try:
            self.config_app.save()
        except OSError:
            pass

    def _toggle_panel(self, show: bool | None = None):
        """Menu Ver → Painel de detalhes (Alt+P); persiste a escolha."""
        visivel = (not self._panel_visible) if show is None else bool(show)
        self._panel_visible = visivel
        if visivel:
            self._pack_panel()
            self._draw_speed_graph()
        else:
            self._panel.pack_forget()
            self._handle.pack_forget()
        try:
            self._var_panel.set(visivel)
        except (AttributeError, tk.TclError):
            pass
        self.config_app.gui_panel = visivel
        try:
            self.config_app.save()
        except OSError:
            pass
        self._status("Painel de detalhes "
                     + ("exibido." if visivel else "oculto."))

    def _apply_panel_theme(self):
        pal = self.pal
        self._handle.configure(bg=pal.frame)
        self._panel.configure(bg=pal.frame)
        self._panel_title.configure(bg=pal.frame, fg=pal.text)
        self._graph.configure(bg=pal.surface, highlightbackground=pal.border)
        self._detail_box.configure(bg=pal.frame)
        for lbl, val in getattr(self, "_detail_rows", []):
            lbl.configure(bg=pal.frame, fg=pal.text_dim)
            val.configure(bg=pal.frame, fg=pal.text)
        self._panel_hint.configure(bg=pal.frame, fg=pal.text_dim)
        self._draw_speed_graph()

    def _update_panels(self, rows: list[dict], total_speed: float):
        """Painel + gráfico: 1 amostra por refresh (mesmo ciclo da lista)."""
        self._panel_rows = rows
        self._speed_hist.push(total_speed)
        self._draw_speed_graph()
        self._render_details()

    def _render_details(self, row: dict | None = None):
        linhas = self.__dict__.get("_detail_rows")
        if not linhas:
            return
        if row is None:
            sel = self.tree.selection() if hasattr(self, "tree") else ()
            row = self._rows_by_id.get(sel[0]) if sel else None
        pairs = detail_rows(row)
        for i, (lbl, val) in enumerate(linhas):
            if i < len(pairs):
                nome, texto = pairs[i]
                lbl.configure(text=nome)
                val.configure(text=texto)
            else:
                lbl.configure(text="")
                val.configure(text="")
        hint = self.__dict__.get("_panel_hint")
        if hint is not None:
            hint.configure(text="" if pairs else "Selecione uma tarefa")

    def _draw_speed_graph(self):
        """Desenha o histórico da velocidade total no Canvas do painel."""
        g = self.__dict__.get("_graph")
        if g is None:
            return
        pal = self.pal
        try:
            w, h = g.winfo_width(), g.winfo_height()
        except tk.TclError:
            return
        if w <= 1:                      # ainda não mapeado (antes do mainloop)
            w = max(60, int(self._panel_width) - 22)
        if h <= 1:
            h = 64
        g.delete("all")
        vals = self._speed_hist.values()
        peak = max(self._speed_hist.peak(), 1.0)
        for frac in (0.5, 1.0):         # grade: meio e topo
            y = 4 + (h - 26) * (1 - frac)
            g.create_line(2, y, w - 2, y, fill=pal.border, dash=(2, 3))
        g.create_text(5, 3, anchor="nw", fill=pal.text_dim,
                      font=("Segoe UI", 8),
                      text=f"máx {human(int(self._speed_hist.peak()))}/s")
        if len(vals) < 2:
            return
        base_y = h - 18
        step = (w - 4) / max(1, GRAPH_POINTS - 1)
        pts: list[float] = []
        for i, v in enumerate(vals):
            pts.extend((2 + i * step, base_y - (h - 28) * (v / peak)))
        poly = [2, base_y, *pts, 2 + (len(vals) - 1) * step, base_y]
        g.create_polygon(poly, fill=pal.accent, outline="", stipple="gray25")
        g.create_line(pts, fill=pal.accent, width=2)

    def _save_layout(self):
        """Grava geometria/painel ao sair (nunca derruba o fechamento)."""
        try:
            geo = clamp_geometry(self.geometry(),
                                 self.winfo_screenwidth(),
                                 self.winfo_screenheight())
            if geo:
                self.config_app.gui_geometry = geo
            self.config_app.gui_panel = bool(
                getattr(self, "_panel_visible", True))
            self.config_app.gui_panel_width = clamp_panel_width(
                getattr(self, "_panel_width", PANEL_DEFAULT_W))
            self.config_app.save()
        except (tk.TclError, OSError, AttributeError):
            pass

    def _build_statusbar(self):
        self.var_status = tk.StringVar(value="pronto")
        bar = ttk.Frame(self, padding=(8, 4, 8, 8))
        bar.pack(fill="x", side="bottom")
        ttk.Label(bar, textvariable=self.var_status,
                  style="Status.TLabel").pack(side="left")

        # progresso AGREGADO de todas as tarefas com tamanho conhecido —
        # barra viva, tipo IDM (algo sempre se mexe na janela)
        self.pbar = ttk.Progressbar(bar, length=240, mode="determinate",
                                    maximum=100.0)
        self.pbar.pack(side="right", padx=(10, 0))
        # tempo restante total (soma do que falta / soma das velocidades)
        self.var_eta_total = tk.StringVar(value="")
        self._lbl_eta = ttk.Label(bar, textvariable=self.var_eta_total,
                                  style="Status.TLabel",
                                  foreground=self.pal.warn)
        self._lbl_eta.pack(side="right", padx=(0, 10))
        self.var_speed = tk.StringVar(value="")
        self._lbl_speed = ttk.Label(bar, textvariable=self.var_speed,
                                    style="Status.TLabel",
                                    foreground=self.pal.accent_dark)
        self._lbl_speed.pack(side="right")

    def _build_menu(self):
        menubar = tk.Menu(self)
        m_file = tk.Menu(menubar, tearoff=0)
        m_file.add_command(label="Adicionar URL…", command=self._dlg_add,
                           accelerator="Ctrl+N")
        m_file.add_separator()
        # iniciar com o sistema (autostart) e atalhos no Menu Iniciar:
        # só onde existe backend (Windows = registro + .lnk, Linux = XDG)
        from minidm import autostart, shortcuts
        tem_marcas = False
        if autostart.supported():
            tem_marcas = True
            self._var_autostart = tk.BooleanVar(
                value=autostart.status()["enabled"])
            m_file.add_checkbutton(label="Iniciar com o sistema",
                                   variable=self._var_autostart,
                                   command=self._toggle_autostart)
        # readback=False: no Windows ler o alvo do .lnk é um subprocesso
        # do PowerShell — o check só precisa saber se o arquivo existe
        if shortcuts.supported():
            tem_marcas = True
            self._var_shortcuts = tk.BooleanVar(
                value=shortcuts.status(readback=False)["enabled"])
            m_file.add_checkbutton(label="Atalhos no Menu Iniciar",
                                   variable=self._var_shortcuts,
                                   command=self._toggle_shortcuts)
        if tem_marcas:
            m_file.add_separator()
        # reabre a instalação da extensão a qualquer momento (mesmo depois
        # de "Agora não" no 1º uso — o flag só evita o popup automático)
        m_file.add_command(label="Instalar extensão do navegador…",
                           command=self._dlg_ext)
        m_file.add_separator()
        m_file.add_command(label="Sair", command=self._really_quit)
        menubar.add_cascade(label="Arquivo", menu=m_file)

        # layout (estilo IDM): liga/desliga o painel lateral de detalhes.
        # A geometria da janela e a largura do painel são salvas ao sair.
        m_view = tk.Menu(menubar, tearoff=0)
        self._var_panel = tk.BooleanVar(value=self._panel_visible)
        m_view.add_checkbutton(label="Painel de detalhes",
                               accelerator="Alt+P", variable=self._var_panel,
                               command=self._toggle_panel)
        menubar.add_cascade(label="Ver", menu=m_view)

        m_help = tk.Menu(menubar, tearoff=0)
        m_help.add_command(label="Sobre", command=self._dlg_about)
        menubar.add_cascade(label="Ajuda", menu=m_help)
        self.config(menu=menubar)
        self.bind("<Control-n>", lambda e: self._dlg_add())
        self.bind("<Alt-p>", lambda e: self._toggle_panel())

    def _toggle_autostart(self):
        """Checkbutton 'Iniciar com o sistema' do menu Arquivo.

        Liga/desliga a chave Run do registro (Windows) ou a desktop
        entry XDG (Linux). Se o sistema negar a escrita, o check volta
        ao estado real e a barra de status explica — nunca um traceback
        na thread da UI.
        """
        from minidm import autostart

        on = bool(self._var_autostart.get())
        try:
            if on:
                cmd = autostart.enable()
                self._status(f"Autostart ativo — abre no login com: {cmd}")
            else:
                autostart.disable()
                self._status("Autostart desligado")
        except Exception as exc:         # noqa: BLE001 — registro nega?
            try:
                self._var_autostart.set(not on)   # volta o check
            except tk.TclError:
                pass
            self._status(f"Autostart: {exc}")

    def _toggle_shortcuts(self):
        """Checkbutton 'Atalhos no Menu Iniciar' do menu Arquivo.

        Cria/remove os .lnk do Menu Iniciar do usuário (Windows) ou a
        desktop entry XDG (Linux) — o zip é portátil, sem instalador.
        Se o sistema negar a escrita, o check volta ao estado real e a
        barra de status explica — nunca um traceback na UI.
        """
        from minidm import shortcuts

        on = bool(self._var_shortcuts.get())
        try:
            if on:
                paths = shortcuts.enable()
                self._status(f"Atalhos criados ({len(paths)}) no Menu "
                             f"Iniciar")
            else:
                shortcuts.disable()
                self._status("Atalhos do Menu Iniciar removidos")
        except Exception as exc:         # noqa: BLE001 — sistema nega?
            try:
                self._var_shortcuts.set(not on)   # volta o check
            except tk.TclError:
                pass
            self._status(f"Atalhos: {exc}")

    def _build_sidebar(self):
        """Barra lateral de categorias estilo IDM (Todas + categorias + contagem)."""
        from minidm.categories import default_categories

        side = ttk.Frame(self, padding=(8, 8, 0, 8))
        side.pack(side="left", fill="y")
        self._side = side

        ttk.Label(side, text="Categorias",
                  font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 6))

        # busca na lista (Ctrl+F): filtra arquivo/URL/título em tempo real
        self._search_entry = tk.Entry(side, relief="flat", bd=4,
                                      font=("Segoe UI", 10))
        self._search_entry.pack(fill="x", pady=(0, 6))
        self._search_entry.insert(0, "")
        self._search_entry.bind("<KeyRelease>", self._on_search)
        self._search_entry.bind("<Escape>",
                                lambda e: (self._search_entry.delete(0, "end"),
                                           self._on_search()))
        ttk.Label(side, text="Buscar:  Ctrl+F", foreground="#777",
                  font=("Segoe UI", 8)).pack(anchor="w", pady=(0, 8))

        self._cat_items: dict[str, str] = {}   # nome -> iid no Listbox
        self._cat_counts: dict[str, int] = {}

        # lista de categorias: primeiro "Todas", depois as do IDM
        names = ["Todas"] + [c.name for c in default_categories()]
        self._cat_list = tk.Listbox(side, exportselection=False, height=len(names),
                                    activestyle="dotbox", font=("Segoe UI", 10),
                                    relief="flat", bd=0, highlightthickness=0)
        self._cat_list.pack(fill="x")
        for n in names:
            self._cat_list.insert("end", f"{n}")
        self._cat_list.selection_set(0)
        self._cat_list.bind("<<ListboxSelect>>", self._on_category)

        # rótulo de contagem p/ a categoria selecionada
        self._var_cat_info = tk.StringVar(value="")
        ttk.Label(side, textvariable=self._var_cat_info, foreground="#777",
                  font=("Segoe UI", 9)).pack(anchor="w", pady=(8, 0))

    def _on_category(self, _event=None):
        sel = self._cat_list.curselection()
        idx = sel[0] if sel else 0
        from minidm.categories import default_categories

        names = ["Todas"] + [c.name for c in default_categories()]
        name = names[idx]
        self._filter_category = "" if name == "Todas" else name
        self._refresh(reschedule=False)

    def _on_search(self, _event=None):
        """Digitação na caixa de busca: filtra a lista em tempo real."""
        self._search = self._search_entry.get().strip()
        self._refresh(reschedule=False)

    def _update_sidebar(self, rows: list[dict]):
        """Reconta por categoria e destaca a selecionada."""
        from minidm.categories import default_categories

        counts: dict[str, int] = {}
        for r in rows:
            key = r.get("effective_category") or ""
            counts[key] = counts.get(key, 0) + 1
        self._cat_counts = counts
        names = ["Todas"] + [c.name for c in default_categories()]
        self._cat_list.delete(0, "end")
        for n in names:
            key = "" if n == "Todas" else n
            c = counts.get(key, 0) if n != "Todas" else len(rows)
            self._cat_list.insert("end", f"{n}  ({c})")
        # re-seleciona a atual
        cur = "Todas" if not self._filter_category else self._filter_category
        idx = names.index(cur) if cur in names else 0
        self._cat_list.selection_clear(0, "end")
        self._cat_list.selection_set(idx)
        sel = self._filter_category
        c = counts.get(sel, 0) if sel else len(rows)
        self._var_cat_info.set(f"{c} tarefa(s) nesta categoria")

    # ------------------------------------------------------- loop principal
    def _schedule(self, ms: int, fn) -> str:
        """`after` registrado p/ ser cancelado no fechamento (sem lixo)."""
        iid = self.after(ms, fn)
        self._timers.add(iid)
        return iid

    def _tick(self):
        """Drena eventos vindos dos workers (thread-safe) e avisa a UI."""
        try:
            while True:
                ev, task = self.events.get_nowait()
                if ev == "done":
                    self._status(f"Concluído: {task.filename}  "
                                 f"sha256={task.sha256}")
                    self._toast(f"Concluído: {task.filename}", kind="done")
                    self._beep()
                elif ev == "error":
                    self._status(f"Erro: {task.filename} — {task.error}")
                    self._toast(f"Erro: {task.filename}", kind="error")
                    self._beep()
        except queue.Empty:
            pass
        self._schedule(REFRESH_MS, self._tick)

    def _on_event(self, event, task):
        """Chamado por threads do scheduler — só enfileira."""
        self.events.put((event, task))

    def _snapshot_loop(self) -> None:
        """Produtora: snapshot (lock de arquivo + disco) FORA da UI.

        Dorme `REFRESH_MS` entre ciclos; `_snap_wake` acelera quando a
        UI precisa de dados frescos (busca/ordem/após ação). Só a
        snapshot mais nova importa — fila de 1 derruba a penúltima.
        Erros (outra instância segurando a fila) viram aviso na barra
        de status, sem derrubar a thread nem congelar a janela.
        """
        while not self._snap_stop.is_set():
            self._snap_wake.wait(REFRESH_MS / 1000.0)
            self._snap_wake.clear()
            if self._snap_stop.is_set():
                break
            try:
                rows, err = self.sched.snapshot(), ""
            except Exception as exc:      # lock: TimeoutError do store
                rows, err = None, str(exc)
            try:
                self._snap_q.get_nowait()  # derruba a velha (mais nova vence)
            except queue.Empty:
                pass
            self._snap_q.put_nowait((rows, err))

    def _drain_snapshot(self) -> None:
        """Atualiza o cache com o que a produtora publicou — nunca bloqueia."""
        try:
            while True:
                rows, err = self._snap_q.get_nowait()
                if rows is not None:
                    self._snap_last = rows
                elif err and err != self._snap_err:
                    self._status(f"Fila: {err}")
                self._snap_err = err
        except queue.Empty:
            pass

    def _refresh(self, reschedule: bool = True):
        self._drain_snapshot()
        rows = self._snap_last          # cache da produtora (sem lock aqui)
        self._update_sidebar(rows)

        # filtro da sidebar (categoria estilo IDM) — usa a categoria efetiva
        # (explícita ou deduzida pela extensão), p/ agrupar tarefas antigas
        if self._filter_category:
            rows = [r for r in rows
                    if (r.get("effective_category") or "") == self._filter_category]

        # busca textual (Ctrl+F): arquivo, URL, título ou ID
        if self._search:
            q = self._search.lower()
            rows = [r for r in rows
                    if q in (r.get("filename") or "").lower()
                    or q in (r.get("url") or "").lower()
                    or q in (r.get("page_title") or "").lower()
                    or q in r["id"].lower()]

        # ordenação por clique no cabeçalho ("" = ordem natural da fila)
        if self._sort_col:
            rows = sort_rows(rows, self._sort_col, self._sort_asc)

        self._rows_by_id = {r["id"]: r for r in rows}
        selected = set(self.tree.selection())
        existing = set(self.tree.get_children())
        seen = set()

        total_speed = 0.0
        active = 0
        for idx, r in enumerate(rows):
            seen.add(r["id"])
            # velocidade suavizada (média 50/50): o ETA não fica pulando
            # a cada amostra de 0,5 s
            raw_speed = r.get("speed") or 0.0
            prev_speed = self._speed_smooth.get(r["id"], 0.0)
            speed = raw_speed if not prev_speed else (prev_speed + raw_speed) / 2
            self._speed_smooth[r["id"]] = speed
            total_speed += speed
            if r["state"] == TaskState.DOWNLOADING:
                active += 1
            # HLS ao vivo: total ainda não existe — mostra "ao vivo"
            # em vez de uma barra mentirosa em 0%
            live = bool(r.get("live")) and \
                r["state"] == TaskState.DOWNLOADING
            if live:
                bar = "ao vivo (sem fim)"
                pct = "--"
            else:
                bar = progress_bar(r["progress"])
                pct = f"{r['progress']*100:.1f}"
            state = STATE_PT.get(r["state"], r["state"])
            # badge de tipo/qualidade (estilo IDM): HLS/DASH/áudio + qualidade
            badge = self._kind_badge(r)
            vals = (
                r["id"],
                r["filename"],
                state,
                badge,
                bar,
                pct,
                f"{human(r['received'])} / {human(r['total'])}",
                f"{human(int(speed))}/s" if speed else "",
                eta(r["received"], r["total"], speed),
                f"{r['segments_done']}/{r['segments_total']}"
                if r["segments_total"] else "",
                r.get("profile") or "",
            )
            # listras zebradas + cor do estado (a linha "anda" visualmente).
            # hover: a linha sob o cursor troca a listra pelo realce da
            # MESMA paridade — linha selecionada nunca ganha o realce
            hovered = r["id"] == getattr(self, "_hover_iid", None) \
                and r["id"] not in selected
            stripe = ("hover-" if hovered else "") + \
                ("odd" if idx % 2 else "even")
            tags = (stripe,)
            st_tag = STATE_TAG.get(r["state"])
            if st_tag:
                tags += (st_tag,)
            if r["id"] in existing:
                self.tree.move(r["id"], "", "end")
                self.tree.item(r["id"], values=vals, tags=tags)
            else:
                self.tree.insert("", "end", iid=r["id"], values=vals, tags=tags)

        for iid in existing - seen:
            self.tree.delete(iid)
        if selected & seen:
            self.tree.selection_set(list(selected & seen))
        # esquece velocidades de tarefas que saíram da lista/filtro
        if set(self._speed_smooth) - seen:
            for k in list(self._speed_smooth):
                if k not in seen:
                    del self._speed_smooth[k]

        # --------- progresso AGREGADO + tempo restante total (barra inferior)
        known = [(r["received"], r["total"]) for r in rows if r.get("total")]
        total_known = sum(t for _, t in known)
        recv_known = sum(min(rv, t) for rv, t in known)
        if total_known:
            self.pbar["value"] = 100.0 * recv_known / total_known
            eta_tot = eta_seconds(recv_known, total_known, total_speed)
            self.var_eta_total.set(
                f"restante {eta(recv_known, total_known, total_speed)}"
                if eta_tot is not None else "restante --:--")
        else:
            self.pbar["value"] = 0.0
            self.var_eta_total.set("")

        cfg = self.config_app
        lim = f" · limite {human(cfg.throttle_bps)}/s" if cfg.throttle_bps else ""
        done_all = sum(1 for r in rows if r["state"] == TaskState.DONE)
        self.var_speed.set(
            f"{active} ativo(s) · {done_all}/{len(rows)} concluídos"
            f" · {human(recv_known)}/{human(total_known)}"
            f" · {cfg.max_concurrent} simultâneos"
            f" · {cfg.max_connections} conexões{lim}"
            f" · total {human(int(total_speed))}/s")

        # painel lateral + gráfico (só na janela real: os testes de UI usam
        # objetos fake sem widgets — atributo no __dict__ evita o
        # __getattr__ recursivo do tkinter)
        if "_speed_hist" in self.__dict__:
            self._update_panels(rows, total_speed)

        if reschedule:
            self._schedule(REFRESH_MS, self._refresh)

    def _status(self, msg: str):
        self.var_status.set(msg)

    def _kind_badge(self, r: dict) -> str:
        return kind_badge(r)

    # ------------------------------------------------- ordenação/toolbar
    def _sort_by(self, col: str):
        """Clique no cabeçalho: ordena; clique de novo inverte."""
        if self._sort_col == col:
            if self._sort_asc:            # 3º clique volta à ordem natural
                self._sort_asc = False
            else:
                self._sort_col = ""
                self._sort_asc = True
        else:
            self._sort_col = col
            self._sort_asc = True
        self._refresh_now()

    def _refresh_now(self):
        """Um ciclo de refresh imediato (a ordenação responde ao clique
        sem esperar o tick periódico de 500 ms). Não reagenda — a cadeia
        periódica continua viva sozinha. Acorda a produtora para a
        próxima snapshot sair na hora; o render usa o cache (instantâneo
        e sem tocar no lock da fila)."""
        self._snap_wake.set()
        self._refresh(reschedule=False)

    def _update_toolbar_state(self):
        """Botões que exigem seleção ficam desligados sem seleção."""
        has = bool(self.tree.selection())
        for btn in (self.btn_pause, self.btn_remove, self.btn_details,
                    self.btn_preview):
            btn.configure(state="normal" if has else "disabled")

    # ------------------------------------------------------------- ações
    def _selected_ids(self) -> list[str]:
        return list(self.tree.selection())

    def _do_start(self):
        ids = self._selected_ids()
        n = self.sched.submit(ids if ids else None)
        self._status(f"{n} tarefa(s) na fila." if ids
                     else f"{n} tarefa(s) selecionada(s) para iniciar.")

    def _do_pause(self):
        ids = self._selected_ids()
        if not ids:
            self._status("Selecione uma tarefa para pausar.")
            return
        ok = sum(1 for i in ids if self.sched.pause(i))
        self._status(f"{ok} tarefa(s) pausada(s) — progresso salvo.")

    def _do_remove(self):
        ids = self._selected_ids()
        if not ids:
            return
        if not messagebox.askyesno(
                "Remover", f"Remover {len(ids)} tarefa(s) da fila?\n"
                "(os arquivos parciais .part serão mantidos — pode retomar "
                "depois re-adicionando a URL)", parent=self):
            return

        def _worker():
            for i in ids:
                self.sched.remove(i)
            self.events.put(("info", None))

        threading.Thread(target=_worker, daemon=True).start()
        self._status("Removendo…")

    def _open_folder(self):
        ids = self._selected_ids()
        path = self._last_dir
        if ids:
            t = self.store.get(ids[0])
            if t:
                path = t.dest_dir
        if os.path.isdir(path):
            os.startfile(path)  # noqa: S606 — intencional no Windows

    # ------------------------------------- menu de contexto / atalhos
    def _build_context_menu(self):
        """Botão direito na lista (estilo IDM)."""
        self._ctx = tk.Menu(self, tearoff=0)
        self._ctx.add_command(label="Iniciar", command=self._do_start,
                              accelerator="F5")
        self._ctx.add_command(label="Pausar", command=self._do_pause)
        self._ctx.add_separator()
        self._ctx.add_command(label="Copiar URL", command=self._copy_urls)
        self._ctx.add_command(label="Abrir pasta", command=self._open_folder)
        self._ctx.add_separator()
        self._ctx.add_command(label="Subir na fila", command=lambda:
                              self._move_sel(-1), accelerator="↑")
        self._ctx.add_command(label="Descer na fila", command=lambda:
                              self._move_sel(1), accelerator="↓")
        self._ctx.add_separator()
        self._ctx.add_command(label="Propriedades", command=self._dlg_details)
        self._ctx.add_command(label="Arquivos do torrent…",
                              command=self._dlg_torrent_files)
        self._ctx.add_command(label="Remover", command=self._do_remove,
                              accelerator="Del")
        self._ctx.add_separator()
        self._ctx.add_command(label="Selecionar tudo",
                              command=self._select_all,
                              accelerator="Ctrl+A")

        def popup(event):
            # garante que a linha sob o cursor está selecionada
            row = self.tree.identify_row(event.y)
            if row and row not in self.tree.selection():
                self.tree.selection_set(row)
            try:
                self._ctx.tk_popup(event.x_root, event.y_root)
            finally:
                self._ctx.grab_release()

        self.tree.bind("<Button-3>", popup)
        self.tree.bind("<Button-2>", popup)   # macOS/botão central

    def _bind_shortcuts(self):
        """Atalhos globais da janela (IDM-like)."""
        self.bind("<Control-n>", lambda e: self._dlg_add())
        self.bind("<Control-f>", lambda e: (self._search_entry.focus_set(),
                                            self._search_entry.select_range(
                                                0, "end")))
        self.bind("<F5>", lambda e: self._do_start())
        self.bind("<Delete>", lambda e: self._do_remove())
        self.bind("<Control-a>", lambda e: (self._select_all(), "break")[1])
        self.bind("<Control-c>", lambda e: self._copy_urls())
        self.bind("<Control-v>", lambda e: self._paste_urls())

    def _select_all(self):
        """Ctrl+A / menu: seleciona todas as linhas (vazio = nada)."""
        rows = self.tree.get_children()
        if rows:
            self.tree.selection_set(rows)

    def _copy_urls(self):
        ids = self._selected_ids()
        urls = [u for u in (self.store.get(i).url if self.store.get(i) else ""
                            for i in ids) if u]
        if not urls:
            self._status("Nenhuma URL para copiar.")
            return
        self.clipboard_clear()
        self.clipboard_append("\n".join(urls))
        self._status(f"{len(urls)} URL(s) copiada(s).")

    def _paste_urls(self):
        """Ctrl+V: mesma coisa que soltar na janela (sem DnD)."""
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return
        self._enqueue_urls(urls_from_clipboard(text))

    def _on_drop(self, urls: list[str]):
        """Soltou algo na janela: adiciona as URLs encontradas."""
        self._enqueue_urls(urls)

    def _enqueue_urls(self, urls: list[str]):
        """Adiciona várias URLs à fila (drop, colagem, arquivo .txt)."""
        if not urls:
            self._status("Nenhuma URL válida no item soltado/colado.")
            return
        from minidm.categories import (category_folder, classify_url,
                                       ensure_folder, get_category)
        from minidm.torrent import is_torrent_url, torrent_name

        added = 0
        for u in urls:
            try:
                torrent = is_torrent_url(u)
                fname = filename_from(u)
                if torrent and not fname.endswith(".torrent"):
                    fname = torrent_name(u)   # infohash curto (igual CLI)
                task = Task(url=u, dest_dir=self._last_dir, filename=fname)
                if torrent:
                    task.kind = "torrent"     # aria2 externo
                    # pasta dedicada a magnets/.torrent (não a última usada)
                    task.category = "Torrents"
                    task.dest_dir = ensure_folder(
                        category_folder(get_category("Torrents"),
                                        self.config_app))
                else:
                    task.category = classify_url(u)
                auto_delegate(task)
                self.store.add(task)
                added += 1
            except Exception as e:               # noqa: BLE001 — UI
                self._status(f"Falha ao adicionar {u}: {e}")
        if added:
            self._status(f"{added} URL(s) adicionada(s) à fila.")
            self._toast(f"{added} download(s) adicionado(s)", kind="info")

    # --------------------------------------------------------- fila/arrasto
    def _move_sel(self, delta: int):
        """Sobe/desce a seleção na fila (menu ↑/↓) — só com ordem natural."""
        ids = self._selected_ids()
        if not ids:
            return
        if self._sort_col:
            # ordenada: arrasto/menu mudariam a ordem exibida, não a fila
            self._status("Volte à ordem da fila (3º clique) p/ reordenar.")
            return
        order = [i for i in self.tree.get_children()]
        # move a seleção uma posição. A varredura é no sentido oposto ao
        # movimento p/ o bloco de itens selecionados não se partir:
        # descer = varrer de baixo p/ cima; subir = de cima p/ baixo.
        sel = set(ids)
        if delta > 0:
            for i in range(len(order) - 2, -1, -1):
                a, b = order[i], order[i + 1]
                if a in sel and b not in sel:
                    order[i], order[i + 1] = b, a
        else:
            for i in range(len(order) - 1):
                a, b = order[i], order[i + 1]
                if b in sel and a not in sel:
                    order[i], order[i + 1] = b, a
        self.store.reorder(order)
        self._refresh_now()
        self.tree.selection_set(ids)
        self._status(f"Fila reordenada ({len(ids)} tarefa(s)).")

    def _bind_row_drag(self):
        """Arrastar linhas reordena a fila (desligado com ordenação ativa)."""
        self.tree.bind("<ButtonPress-1>", self._on_row_press, add="+")
        self.tree.bind("<B1-Motion>", self._on_row_motion, add="+")
        self.tree.bind("<ButtonRelease-1>", self._on_row_release, add="+")

    def _on_row_press(self, event):
        self._drag_iid = self.tree.identify_row(event.y)
        self._drag_moved = False

    def _on_row_motion(self, event):
        if not self._drag_iid or self._sort_col:
            return
        row = self.tree.identify_row(event.y)
        if row and row != self._drag_iid and not self._drag_moved:
            self._drag_moved = True

    def _on_row_release(self, event):
        if not self._drag_iid or not self._drag_moved:
            self._drag_iid = None
            return
        src, self._drag_iid = self._drag_iid, None
        if self._sort_col:           # ordenada: arrasto não reordena
            self._status("Volte à ordem da fila (3º clique) p/ arrastar.")
            return
        target = self.tree.identify_row(event.y)
        order = [i for i in self.tree.get_children() if i != src]
        if not target:
            order.append(src)
        else:
            order.insert(order.index(target), src)
        self.store.reorder(order)
        self._refresh_now()
        self.tree.selection_set(src)
        self._status("Fila reordenada por arrasto.")

    # -------------------------------------------------------- hover/linha
    def _on_row_hover(self, event):
        """<Motion>: realça a linha sob o cursor (padrão IDM/Explorer).

        `identify_row(y)` devolve "" no cabeçalho/nos vãos -> limpa o
        realce. Só repinta quando a linha REALMENTE muda (o Motion dispara
        a dezenas de vezes por segundo; trocar de linha é ~1 por 20 px).
        """
        self._hover_set(self.tree.identify_row(event.y) or None)

    def _on_row_leave(self, _event):
        """<Leave>: mouse saiu da lista -> linha volta ao normal."""
        self._hover_set(None)

    def _on_tree_select(self, _event):
        """Seleção mudou: a seleção vence o hover (e atualiza toolbar)."""
        self._retag_row(getattr(self, "_hover_iid", None))
        self._update_toolbar_state()
        render = getattr(self, "_render_details", None)
        if render is not None:
            render()

    def _hover_set(self, iid: str | None):
        """Move o realce p/ `iid` (sem ação se ainda é a mesma linha)."""
        prev = getattr(self, "_hover_iid", None)
        if iid == prev:
            return
        self._hover_iid = iid
        if prev:
            self._retag_row(prev)
        if iid:
            self._retag_row(iid)

    def _retag_row(self, iid: str | None):
        """Reescreve as tags de `iid`: listra (ou hover) + estado.

        A listra par/ímpar vigente é reaproveitada (mesma paridade no
        realce), os demais tags de estado ficam intactos e a linha
        selecionada perde o hover — seleção sempre vence.
        """
        if not iid or not hasattr(self, "tree"):
            return
        try:
            tags = list(self.tree.item(iid, "tags"))
        except tk.TclError:                # linha sumiu no refresh
            return
        stripe = next((t for t in tags if t in STRIPE_TAGS), "even")
        keep = tuple(t for t in tags if t not in STRIPE_TAGS)
        # normaliza p/ a listra base e decide realce de novo a cada chamada
        base = stripe.removeprefix("hover-")
        if iid == getattr(self, "_hover_iid", None) \
                and iid not in self.tree.selection():
            stripe = "hover-" + base
        else:
            stripe = base
        self.tree.item(iid, tags=(stripe, *keep))

    # ------------------------------------------------------------- toasts
    def _toast(self, msg: str, *, kind: str = "info", u: str = "",
               ms: int = 4000):
        """Cartão flutuante de feedback (concluído/erro/novo download)."""
        pal = self.pal
        colors = {"info": pal.accent, "done": pal.success,
                  "error": pal.error, "warn": pal.warn}
        top = tk.Toplevel(self)
        top.wm_overrideredirect(True)
        w, h = 340, 54
        x = self.winfo_rootx() + self.winfo_width() - w - 16
        y = self.winfo_rooty() + self.winfo_height() - h - 46
        top.geometry(f"{w}x{h}+{x}+{y}")
        top.configure(bg=colors.get(kind, pal.accent))
        # escuro: as cores de toast são claras -> texto escuro (WCAG ≥4.5)
        toast_fg = "#14161a" if pal.name == "dark" else "#ffffff"
        lbl = tk.Label(top, text=msg, bg=colors.get(kind, pal.accent),
                       fg=toast_fg, font=("Segoe UI", 10), anchor="w",
                       justify="left", padx=12, pady=8, wraplength=w - 24)
        lbl.pack(fill="both", expand=True)
        if u:
            lbl.bind("<Button-1>", lambda e: os.startfile(u))  # noqa: S606
        top.attributes("-topmost", True)
        self._toasts.append(top)

        def _close():
            try:
                top.destroy()
            except tk.TclError:
                pass
            if top in self._toasts:
                self._toasts.remove(top)

        self._schedule(ms, _close)

    def _beep(self):
        """Som curto de conclusão (config `notify_sound`)."""
        if not getattr(self.config_app, "notify_sound", True):
            return
        try:
            import winsound

            winsound.MessageSound(winsound.MB_OK, winsound.SND_ASYNC)
        except Exception:                     # pragma: no cover
            try:
                self.bell()
            except tk.TclError:
                pass

    # ---------------------------------------------------------- diálogos
    def _dlg_add(self):
        dlg = AddDialog(self, self._last_dir)
        self.wait_window(dlg)
        if not dlg.result:
            return
        spec = dlg.result
        from minidm.torrent import is_torrent_url

        task = Task(
            url=spec["url"],
            dest_dir=spec["dir"],
            filename=spec["filename"],
            category=spec.get("category", ""),
            mirrors=spec["mirrors"],
            expected_sha256=spec["sha256"] or None,
            proxy=spec["proxy"],
            cookie=spec["cookie"],
        )
        if is_torrent_url(spec["url"]):
            task.kind = "torrent"   # magnet/.torrent -> aria2 (igual CLI/API)
        auto_delegate(task)     # link de página (YouTube…) -> yt-dlp
        self.store.add(task)
        self._last_dir = spec["dir"]
        self._status(f"[{task.id}] {task.filename} adicionado.")
        if spec["start"]:
            self.sched.submit([task.id])

    def _dlg_settings(self):
        dlg = SettingsDialog(self, self.config_app)
        self.wait_window(dlg)
        if not dlg.saved:
            return
        self.config_app = dlg.cfg
        self.sched.config = dlg.cfg
        if dlg.cfg.throttle_bps > 0:
            from minidm.throttle import TokenBucket
            self.sched.bucket = TokenBucket(dlg.cfg.throttle_bps)
        else:
            self.sched.bucket = None
        self._status("Configurações salvas.")

    def _dlg_details(self, _event=None):
        ids = self._selected_ids()
        if not ids:
            return
        t = self.store.get(ids[0])
        if t:
            DetailsDialog(self, t, row=self._rows_by_id.get(ids[0]))

    def _dlg_torrent_files(self, _event=None):
        """Torrent: escolher os arquivos (magnet só depois dos metadados)."""
        ids = self._selected_ids()
        if not ids:
            return
        tid = ids[0]
        row = self._rows_by_id.get(tid) or {}
        t = self.store.get(tid)
        if t is None:
            return
        if t.kind != "torrent" and not t.url.lower().startswith("magnet:"):
            messagebox.showinfo("Arquivos do torrent",
                                "A tarefa selecionada não é um torrent.",
                                parent=self)
            return
        files = row.get("files") or []
        if not files:
            messagebox.showinfo(
                "Arquivos do torrent",
                "Os arquivos ainda não estão disponíveis.\n\n"
                "Em magnet, a lista chega junto com os metadados (alguns "
                "segundos após o download começar) — reabra este diálogo "
                "depois; no painel de detalhes ela aparece sozinha.",
                parent=self)
            return
        TorrentFilesDialog(self, self, t, files, row.get("select") or [])

    def _dlg_preview(self, _event=None):
        """Abre o visualizador com a URL da tarefa selecionada (ou pede uma)."""
        ids = self._selected_ids()
        url = ""
        if ids:
            t = self.store.get(ids[0])
            if t:
                url = t.url

        def _add(u, q, res):
            self._enqueue_media(u, q, res)

        dlg = MediaPreviewDialog(self, url, self.config_app, on_add=_add)
        self.wait_window(dlg)

    def _enqueue_media(self, url: str, q: dict, res: dict):
        """Cria uma tarefa a partir de uma escolha do visualizador."""
        task = Task(
            url=q.get("url") or url,
            dest_dir=self._last_dir,
            filename=res.get("filename") or filename_from(q.get("url") or url),
            kind="hls" if "hls" in (q.get("kind", ""), res.get("kind", "")) else
                 ("dash" if "dash" in (q.get("kind", ""),
                                       res.get("kind", "")) else "file"),
            referer=url,
            page_title=res.get("page_title", ""),
            quality_label=q.get("label", ""),
            user_agent=self.config_app.user_agent,
        )
        auto_delegate(task)
        self.store.add(task)
        self.sched.submit([task.id])
        self._status(f"[{task.id}] {task.filename} — {q.get('label', '')} na fila.")

    def _dlg_about(self):
        messagebox.showinfo(
            "Sobre",
            f"minidm {__version__}\n\n"
            "Gerenciador de downloads didático, com código próprio.\n"
            "Inspirado nos conceitos de segmentação, retomada e fila —\n"
            "documentados na análise de arquitetura em docs/analise-idm.md.",
            parent=self)

    def _dlg_welcome(self):
        """Onboarding: dicas rápidas na primeira execução (uma vez)."""
        if getattr(self.config_app, "onboarding_done", False):
            return
        tips = (
            "Bem-vindo ao minidm!\n\n"
            "• Arraste URLs (ou arquivos .url) para esta janela — ou use "
            "Ctrl+V\n"
            "• Ctrl+F busca na lista; clique nos cabeçalhos para ordenar\n"
            "• Botão direito: iniciar, pausar, copiar URL, reordenar a "
            "fila\n"
            "• Arraste as linhas para escolher qual baixa primeiro\n"
            "• A API do navegador já vem ligada: instale a extensão em "
            "browser_ext/\n"
            "• Tema claro/escuro no botão «Tema» da barra\n\n"
            "Dica: use `python -m minidm add <url>` no terminal para "
            "enfileirar sem abrir a janela."
        )
        messagebox.showinfo("Boas-vindas", tips, parent=self)
        self.config_app.onboarding_done = True
        try:
            self.config_app.save()
        except OSError:
            pass
        # logo depois do onboarding: extensão do navegador (1º uso)
        if not getattr(self.config_app, "ext_setup_done", False):
            self._schedule(150, self._maybe_ext_first_run)

    # ------------------------------------------------- extensão do navegador
    def _maybe_ext_first_run(self, force: bool = False):
        """1º uso (ou menu): oferece a instalação da extensão.

        A varredura de perfis (Chrome/Edge/Brave em LOCALAPPDATA) roda
        numa thread e o resultado volta ao mainloop por polling curto —
        nenhum widget é tocado fora da thread principal.
        """
        if not force and getattr(self.config_app, "ext_setup_done", False):
            return
        if getattr(self, "_ext_busy", False):
            return                       # varredura/diálogo já em andamento
        self._ext_busy = True

        def scan():
            from minidm import extsetup
            return extsetup.first_run_plan(self.config_app.data_dir)

        def done(kind, val):
            self._ext_busy = False
            if kind == "err":
                if force:
                    messagebox.showerror(
                        "Extensão do navegador",
                        f"Não deu para verificar os navegadores:\n{val}",
                        parent=self)
                return
            # no menu (force) o diálogo abre mesmo se já houver instalação —
            # dá p/ instalar nos outros navegadores ou repetir a política
            if val.get("offer") or (force and val.get("browsers")):
                self._dlg_ext_install(val)
                return
            self._mark_ext_setup_done()
            if force:
                if val.get("installed"):
                    messagebox.showinfo(
                        "Extensão do navegador",
                        "A extensão do minidm já está instalada no "
                        "navegador.", parent=self)
                else:
                    messagebox.showinfo(
                        "Extensão do navegador",
                        "Nenhum Chrome/Edge/Brave encontrado nesta "
                        "máquina.\nA pasta da extensão está em "
                        f"{val.get('ext_dir', '')}.", parent=self)

        self._ext_bg(scan, done)

    def _dlg_ext(self):
        """Menu Arquivo: reabre a oferta da extensão a qualquer momento."""
        self._maybe_ext_first_run(force=True)

    def _ext_bg(self, fn, done) -> None:
        """Roda ``fn`` fora da UI e entrega ``(ok|err, valor)`` no mainloop."""
        box: "queue.Queue" = queue.Queue(maxsize=1)

        def work():
            try:
                box.put(("ok", fn()))
            except Exception as e:     # noqa: BLE001 — vira diálogo, não traceback
                box.put(("err", e))

        def poll():
            try:
                kind, val = box.get_nowait()
            except queue.Empty:
                self._schedule(120, poll)
                return
            done(kind, val)

        threading.Thread(target=work, daemon=True).start()
        self._schedule(120, poll)

    def _mark_ext_setup_done(self) -> None:
        self.config_app.ext_setup_done = True
        try:
            self.config_app.save()
        except OSError:
            pass

    def _dlg_ext_install(self, plan: dict):
        """Consentimento do 1º uso: automático, passo a passo ou agora não."""
        browsers = ", ".join(plan.get("browsers") or ["Chrome", "Edge"])
        dlg = tk.Toplevel(self)
        dlg.title("Extensão do navegador")
        dlg.transient(self)
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="Instalar a extensão do minidm?",
                  font=("Segoe UI", 12, "bold")).pack(anchor="w")
        ja = ("A extensão já aparece instalada em pelo menos um navegador; "
              "instalar de novo é opcional.\n\n"
              if plan.get("installed") else "")
        ttk.Label(
            frm, justify="left", wraplength=470,
            text=(ja + f"A extensão envia downloads para o minidm direto do "
                  f"navegador ({browsers}).\n\n"
                  "Automático: grava uma política do navegador; ao "
                  "reiniciar, o Chrome/Edge baixa a extensão sozinho "
                  "(o navegador pode avisar que ela é gerenciada).\n"
                  "O passo a passo abre a pasta e ensina o «Carregar "
                  "expandida»."),
        ).pack(anchor="w", pady=(8, 14))
        btns = ttk.Frame(frm)
        btns.pack(fill="x")

        def fechar(fn):
            dlg.destroy()
            fn()

        auto = ttk.Button(btns, text="Instalar automaticamente",
                          command=lambda: fechar(self._ext_install_auto),
                          padding=(12, 8))
        auto.pack(side="left")
        ttk.Button(btns, text="Passo a passo",
                   command=lambda: fechar(self._ext_install_guided),
                   padding=(12, 8)).pack(side="left", padx=8)
        nao = ttk.Button(btns, text="Agora não",
                         command=lambda: fechar(self._mark_ext_setup_done),
                         padding=(12, 8))
        nao.pack(side="right")
        dlg.bind("<Escape>", lambda e: fechar(self._mark_ext_setup_done))
        dlg.protocol("WM_DELETE_WINDOW",
                     lambda: fechar(self._mark_ext_setup_done))
        dlg.update_idletasks()
        # centraliza sobre a janela principal
        x = self.winfo_rootx() + (self.winfo_width() - dlg.winfo_width()) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dlg.winfo_height()) // 3
        dlg.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        dlg.grab_set()
        auto.focus_set()        # foco no caminho recomendado (teclado)

    def _ext_install_auto(self) -> None:
        """Automático: CRX3 + update.xml + política (Chrome/Edge)."""
        self._mark_ext_setup_done()
        self._status("Instalando a extensão do navegador…")
        self._ext_busy = True
        port = self.config_app.api_port
        data = self.config_app.data_dir

        def work():
            from minidm import extsetup
            return extsetup.install_policy(data, api_port=port)

        def done(kind, val):
            self._ext_busy = False
            if kind == "err":
                messagebox.showerror(
                    "Extensão do navegador",
                    f"Não deu para instalar automaticamente:\n{val}\n\n"
                    "Use «Instalar extensão do navegador…» no menu "
                    "Arquivo e escolha «Passo a passo».", parent=self)
                return
            ok = [b for b, r in (val.get("policy_keys") or {}).items()
                  if r and not str(r).startswith("erro:")]
            if not ok:
                messagebox.showwarning(
                    "Extensão do navegador",
                    "A política não foi gravada (registro negado).\n"
                    "Use «Instalar extensão do navegador…» no menu "
                    "Arquivo e escolha «Passo a passo».", parent=self)
                return
            if not val.get("api_running"):
                messagebox.showwarning(
                    "Extensão do navegador",
                    "Política gravada, mas a API local não está "
                    "rodando — o navegador não consegue baixar o CRX.\n"
                    "Ligue «API do navegador» na barra e reabra o "
                    "navegador.", parent=self)
                return
            messagebox.showinfo(
                "Extensão do navegador",
                "Pronto: política gravada em " + ", ".join(ok) + ".\n"
                "Feche e abra o navegador — ele baixa a extensão do "
                "minidm sozinho.", parent=self)

        self._ext_bg(work, done)

    def _ext_install_guided(self) -> None:
        """Passo a passo: copia o caminho, abre a pasta e mostra as etapas."""
        self._mark_ext_setup_done()
        from minidm import extsetup
        try:
            rep = extsetup.guided(self.config_app.data_dir)
        except Exception as e:         # noqa: BLE001 — vira diálogo
            messagebox.showerror("Extensão do navegador", str(e),
                                 parent=self)
            return
        passos = "\n".join(f"{i}. {s}"
                           for i, s in enumerate(rep["steps"], 1))
        messagebox.showinfo(
            "Extensão do navegador — passo a passo",
            f"Pasta: {rep['ext_dir']}\n"
            "(caminho copiado para a área de transferência)\n\n"
            f"{passos}", parent=self)

    # ------------------------------------------------------------ extras
    def _toggle_clipboard(self):
        if self.var_clip.get():
            self._clipboard_stop.clear()
            self._clipboard_on = True

            def _watch():
                def on_url(url: str):
                    task = Task(url=url, dest_dir=self._last_dir,
                                filename=filename_from(url))
                    auto_delegate(task)   # link de página -> yt-dlp
                    self.store.add(task)
                    self.sched.submit([task.id])
                    self.events.put(("info", None))

                clipboard_mod.watch(on_url,
                                    interval=self.config_app.clipboard_interval,
                                    stop=self._clipboard_stop)

            threading.Thread(target=_watch, daemon=True).start()
            self._status("Observando a área de transferência…")
        else:
            self._clipboard_stop.set()
            self._clipboard_on = False
            self._status("Área de transferência desligada.")

    def _toggle_api(self):
        """Checkbox da toolbar: liga/desliga a API e persiste a escolha
        em `api_enabled` (na próxima abertura já vem assim)."""
        try:
            if self.var_api.get():
                self._start_api()
            else:
                self._stop_api()
                self._status("API do navegador desligada.")
        except OSError as e:
            # porta ocupada (outro minidm/daemon já serve a API): avisa e
            # desmarca o checkbox em vez de quebrar a GUI
            self.var_api.set(False)
            self._status(f"API não iniciada (porta "
                         f"{self.config_app.api_port} em uso): {e}")
        self.config_app.api_enabled = bool(self.var_api.get())
        try:
            self.config_app.save()
        except OSError:
            pass

    def _start_api(self):
        if self._api_server:
            return
        from minidm.server import App, make_handler
        from http.server import ThreadingHTTPServer

        app = App(self.store, self.sched, self.config_app)
        # "Escolher…" da webui: o askdirectory precisa do thread que tem
        # o root do Tk — a API registra este caminho e o diálogo abre no
        # mainloop (POST /browse → aqui → caminho de volta p/ o campo)
        app.browse = self._browse_via_gui
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", self.config_app.api_port), make_handler(app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._api_server = httpd
        self._status(f"API do navegador ativa em "
                     f"http://127.0.0.1:{self.config_app.api_port} — "
                     f"a extensão já pode enviar links")

    def _browse_via_gui(self, initial: str = "") -> str:
        """Seletor de pastas da webui no Tk PRINCIPAL (POST /browse).

        A API atende numa thread HTTP e o `filedialog` precisa do
        thread que owns o root — o `after` encaixa o diálogo no
        mainloop e a fila devolve o caminho escolhido ("" = cancelou).
        """
        q: "queue.Queue[str]" = queue.Queue(maxsize=1)

        def job():
            try:
                d = filedialog.askdirectory(
                    parent=self, title="Escolher pasta de destino",
                    initialdir=initial if os.path.isdir(initial)
                    else os.path.expanduser("~"))
            except Exception:
                d = ""
            q.put(d or "")

        self.after(0, job)
        try:
            return q.get(timeout=300)
        except queue.Empty:
            raise RuntimeError("a interface gráfica não respondeu — "
                               "tente de novo") from None

    def _stop_api(self):
        if self._api_server:
            self._api_server.shutdown()
            self._api_server.server_close()
            self._api_server = None

    def _on_close(self):
        # fechar p/ bandeja (close_to_tray): some da tela, a fila e a API
        # seguem rodando; sair de verdade é o menu "Sair" (e o item
        # "Sair" da própria bandeja)
        if (self.config_app.close_to_tray and self._tray is not None
                and self._tray.visible):
            try:
                self.withdraw()
            except tk.TclError:
                pass
            return
        self._really_quit()

    def _really_quit(self):
        """Encerra de verdade: para API, timers, scheduler e a bandeja."""
        if self._tray is not None:
            tray, self._tray = self._tray, None
            tray.destroy()
        self._clipboard_stop.set()
        self._snap_stop.set()       # para a produtora da snapshot
        self._stop_api()
        # cancela os `after` periódicos (tick/refresh/welcome/toasts)
        for iid in list(self._timers):
            try:
                self.after_cancel(iid)
            except tk.TclError:
                pass
        self._timers.clear()
        # downloads em andamento? snapshot com fallback pro cache: se a
        # fila estiver travada por outra instância, não trava a SAÍDA
        try:
            rows = self.sched.snapshot()
        except Exception:                      # noqa: BLE001
            rows = self._snap_last
        busy = any(r["state"] == TaskState.DOWNLOADING for r in rows)
        if busy and not messagebox.askyesno(
                "Sair", "Há downloads em andamento.\n"
                "O progresso será salvo e você pode retomar depois.\n\n"
                "Sair mesmo assim?", parent=self):
            return
        self.sched.shutdown(wait=False)
        self._save_layout()         # geometria + painel (próxima abertura)
        self.destroy()

    # ------------------------------------------------------- bandeja (tray)
    def setup_tray(self) -> None:
        """Cria o ícone de bandeja (Windows) e liga o poll das ações.

        Fora do Windows (ou se falhar) `show()` devolve False e o
        fechar da janela continua saindo normal.
        """
        tray = TrayIcon(tip="minidm",
                        icon_path=ensure_ico(self.config_app.data_dir))
        if tray.show():
            self._tray = tray
            self._schedule(300, self._poll_tray)

    def _poll_tray(self) -> None:
        """Lê as ações da bandeja — sempre na thread do tkinter."""
        if self._tray is None:
            return
        act = self._tray.poll()
        if act == "open":
            self._restore_from_tray()
        elif act == "quit":
            self._really_quit()
            return
        if self._tray is not None:      # pode ter saído no _really_quit
            self._schedule(300, self._poll_tray)

    def _restore_from_tray(self) -> None:
        """Volta a janela (escondida na bandeja) para a tela."""
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except tk.TclError:
            pass


# --------------------------------------------------------------- AddDialog
class _CfgForDialog:
    """Mini-adaptador: `category_folder` espera um objeto com `download_base`."""

    def __init__(self, download_base: str):
        self.download_base = download_base


class AddDialog(tk.Toplevel):
    def __init__(self, parent, last_dir: str):
        super().__init__(parent)
        self.title("Adicionar URL")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result = None
        self._last_dir = last_dir
        self._base = resolve_base(AppConfig.load())   # pasta base das categorias

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        self.var_url = tk.StringVar()
        from minidm.categories import default_categories, category_folder, \
            ensure_folder, resolve_base

        self._cfg_base = resolve_base(AppConfig.load())
        self._cats = default_categories()
        self.var_cat = tk.StringVar(value=self._cats[0].name)   # Vídeos
        self._cat_manual = False    # usuário escolheu categoria/pasta
        default_dir = ensure_folder(
            category_folder(self._cats[0], _CfgForDialog(self._cfg_base)))
        self.var_dir = tk.StringVar(value=default_dir)
        self.var_name = tk.StringVar()
        self.var_mirrors = tk.StringVar()
        self.var_sha = tk.StringVar()
        self.var_segments = tk.IntVar(value=0)
        self.var_start = tk.BooleanVar(value=True)

        def row(label, widget, r):
            ttk.Label(body, text=label).grid(row=r, column=0, sticky="w",
                                             pady=(0, 8))
            widget.grid(row=r, column=1, sticky="ew", pady=(0, 8))

        e = ttk.Entry(body, textvariable=self.var_url, width=64)
        row("URL:", e, 0)
        e.focus_set()

        # categoria estilo IDM: define a pasta automaticamente
        catframe = ttk.Frame(body)
        self.var_cat_cb = ttk.Combobox(
            catframe, state="readonly", width=22,
            values=[c.name for c in self._cats],
            textvariable=self.var_cat)
        self.var_cat_cb.pack(side="left")
        self.var_cat_cb.bind("<<ComboboxSelected>>", self._on_category)
        ttk.Label(catframe, text="(define a pasta de destino)"
                  ).pack(side="left", padx=(8, 0))
        row("Categoria:", catframe, 1)

        dirframe = ttk.Frame(body)
        ttk.Entry(dirframe, textvariable=self.var_dir).pack(
            side="left", fill="x", expand=True)
        ttk.Button(dirframe, text="…", width=3,
                   command=self._pick_dir).pack(side="left", padx=(6, 0))
        row("Pasta de destino:", dirframe, 2)
        row("Nome do arquivo:", ttk.Entry(body, textvariable=self.var_name,
                                          width=64), 3)
        row("Mirrors (um por linha):",
            ttk.Entry(body, textvariable=self.var_mirrors, width=64), 4)
        row("SHA-256 esperado (opcional):",
            ttk.Entry(body, textvariable=self.var_sha, width=64), 5)

        segframe = ttk.Frame(body)
        ttk.Label(segframe, text="Segmentos:").pack(side="left")
        ttk.Spinbox(segframe, from_=0, to=64, textvariable=self.var_segments,
                    width=5).pack(side="left", padx=(6, 0))
        ttk.Label(segframe, text="(0 = automático)").pack(side="left",
                                                          padx=(6, 0))
        ttk.Checkbutton(segframe, text="Começar agora",
                        variable=self.var_start).pack(side="left",
                                                      padx=(20, 0))
        row("", segframe, 6)

        btns = ttk.Frame(body)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(btns, text="Cancelar",
                   command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Adicionar",
                   command=self._ok).pack(side="right")

        body.columnconfigure(1, weight=1)
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())
        # magnet/.torrent detectado na URL -> categoria Torrents sozinha
        self.var_url.trace_add("write", self._on_url)

    def _on_url(self, *_args):
        """URL de torrent seleciona a categoria Torrents (se o usuário
        ainda não escolheu outra)."""
        if self._cat_manual:
            return
        from minidm.torrent import is_torrent_url

        if is_torrent_url(self.var_url.get()) \
                and self.var_cat.get() != "Torrents":
            self.var_cat.set("Torrents")
            self._apply_category()

    def _pick_dir(self):
        d = filedialog.askdirectory(parent=self, initialdir=self.var_dir.get())
        if d:
            self._cat_manual = True      # pasta escolhida à mão
            self.var_dir.set(d)

    def _on_category(self, _event=None):
        """Trocar a categoria move a pasta de destino (estilo IDM)."""
        self._cat_manual = True
        self._apply_category()

    def _apply_category(self):
        from minidm.categories import category_folder, ensure_folder, \
            get_category

        cat = get_category(self.var_cat.get())
        if cat:
            self.var_dir.set(ensure_folder(
                category_folder(cat, _CfgForDialog(self._cfg_base))))

    def _ok(self):
        url = self.var_url.get().strip()
        if not url.lower().startswith(("http://", "https://", "magnet:")):
            messagebox.showerror("URL inválida",
                                 "Informe uma URL http://, https:// ou "
                                 "magnet:?xt=…",
                                 parent=self)
            return
        d = self.var_dir.get().strip() or self.var_dir.get()
        name = self.var_name.get().strip() or filename_from(url)
        from minidm.torrent import is_torrent_url, torrent_name

        if is_torrent_url(url) and not name.endswith(".torrent"):
            # magnet não tem nome no URL: infohash curto até o aria2
            # entregar o nome real dos metadados (igual à CLI)
            name = torrent_name(url)
        mirrors = [m.strip() for m in
                   self.var_mirrors.get().splitlines() if m.strip()]
        sha = self.var_sha.get().strip().lower()
        if sha and (len(sha) != 64 or any(c not in "0123456789abcdef"
                                          for c in sha)):
            messagebox.showerror("SHA-256 inválido",
                                 "Deve ter 64 caracteres hexadecimais.",
                                 parent=self)
            return
        self.result = {
            "url": url,
            "dir": d,
            "filename": name,
            "category": self.var_cat.get().strip(),
            "mirrors": mirrors,
            "sha256": sha,
            "segments": self.var_segments.get(),
            "start": self.var_start.get(),
            "proxy": "",
            "cookie": "",
        }
        self.destroy()


# ------------------------------------------------------------ SettingsDialog
class SettingsDialog(tk.Toplevel):
    def __init__(self, parent, cfg: AppConfig):
        super().__init__(parent)
        self.title("Configurações")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.saved = False
        self.cfg = cfg

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        self.vars = {}

        def num(label, key, r, hint=""):
            ttk.Label(body, text=label).grid(row=r, column=0, sticky="w",
                                             pady=(0, 8))
            v = tk.StringVar(value=str(getattr(cfg, key)))
            ttk.Entry(body, textvariable=v, width=12).grid(
                row=r, column=1, sticky="w", pady=(0, 8), padx=(8, 0))
            if hint:
                ttk.Label(body, text=hint, foreground="#777").grid(
                    row=r, column=2, sticky="w", padx=(8, 0))
            self.vars[key] = (v, int)

        def txt(label, key, r, hint=""):
            ttk.Label(body, text=label).grid(row=r, column=0, sticky="w",
                                             pady=(0, 8))
            v = tk.StringVar(value=str(getattr(cfg, key)))
            ttk.Entry(body, textvariable=v, width=40).grid(
                row=r, column=1, columnspan=2, sticky="ew", pady=(0, 8))
            if hint:
                ttk.Label(body, text=hint, foreground="#777").grid(
                    row=r, column=3, sticky="w", padx=(8, 0))
            self.vars[key] = (v, str)

        ttk.Label(body, text="Concorrência", font=("Segoe UI", 10, "bold")
                  ).grid(row=0, column=0, sticky="w", pady=(0, 6))
        num("Downloads simultâneos:", "max_concurrent", 1)
        num("Conexões HTTP máx.:", "max_connections", 2,
            "compartilhadas entre todos")
        num("Segmentos por download:", "segments", 3, "0 = automático")

        ttk.Label(body, text="Resiliência e banda",
                  font=("Segoe UI", 10, "bold")
                  ).grid(row=4, column=0, sticky="w", pady=(10, 6))
        num("Tentativas por segmento:", "retries", 5)
        num("Limite de banda (bytes/s):", "throttle_bps", 6, "0 = sem limite")

        ttk.Label(body, text="Rede", font=("Segoe UI", 10, "bold")
                  ).grid(row=7, column=0, sticky="w", pady=(10, 6))
        txt("Proxy:", "proxy", 8, "http://host:port ou socks5://host:port")
        txt("Cookie:", "cookie", 9, "header Cookie completo")
        txt("User-Agent:", "user_agent", 10)

        ttk.Label(body, text="Verificação", font=("Segoe UI", 10, "bold")
                  ).grid(row=11, column=0, sticky="w", pady=(10, 6))
        self.var_sig = tk.BooleanVar(value=cfg.verify_signatures)
        ttk.Checkbutton(body, text="Verificar assinatura Authenticode "
                                   "(.exe/.dll/.msi)",
                        variable=self.var_sig).grid(
            row=12, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self.var_chk = tk.BooleanVar(value=cfg.remote_checksums)
        ttk.Checkbutton(body, text="Buscar checksums publicados "
                                   "(<arquivo>.sha256 / .md5)",
                        variable=self.var_chk).grid(
            row=13, column=0, columnspan=3, sticky="w", pady=(0, 8))

        btns = ttk.Frame(body)
        btns.grid(row=14, column=0, columnspan=4, sticky="e", pady=(12, 0))
        ttk.Button(btns, text="Cancelar",
                   command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Salvar", command=self._save).pack(side="right")

        body.columnconfigure(1, weight=1)
        self.bind("<Escape>", lambda e: self.destroy())

    def _save(self):
        try:
            for key, (var, typ) in self.vars.items():
                raw = var.get().strip()
                setattr(self.cfg, key, typ(raw))
        except ValueError:
            messagebox.showerror("Valor inválido",
                                 "Verifique os campos numéricos.", parent=self)
            return
        self.cfg.verify_signatures = self.var_sig.get()
        self.cfg.remote_checksums = self.var_chk.get()
        self.cfg.save()
        self.saved = True
        self.destroy()


# ---------------------------------------------------------- TorrentFilesDialog
class TorrentFilesDialog(tk.Toplevel):
    """Escolher os arquivos de um torrent (select-file do aria2).

    Índices 1-based; "todos marcados" volta para [] (o padrão do aria2).
    """

    def __init__(self, parent, app, task: Task, files: list, select):
        super().__init__(parent)
        self.title(f"Arquivos do torrent — {task.filename or task.id}")
        self.geometry("680x460")
        self.transient(parent)
        self._app = app
        self._task = task
        self._files = list(files)
        from minidm.torrent import normalize_select

        sel = normalize_select(select)
        validos = set(range(1, len(self._files) + 1))
        self._sel = ({i for i in sel if i in validos} if sel
                     else set(validos))

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Desmarque o que NÃO deve ser baixado:",
                  font=("Segoe UI", 10, "bold")).pack(anchor="w")

        wrap = ttk.Frame(body)
        wrap.pack(fill="both", expand=True, pady=(8, 6))
        self.tree = ttk.Treeview(wrap, columns=("sel", "arq", "tam"),
                                 show="headings", selectmode="browse")
        self.tree.heading("sel", text="")
        self.tree.heading("arq", text="Arquivo")
        self.tree.heading("tam", text="Tamanho")
        self.tree.column("sel", width=42, anchor="center", stretch=False)
        self.tree.column("arq", width=480, anchor="w")
        self.tree.column("tam", width=100, anchor="e", stretch=False)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for i, f in enumerate(self._files, start=1):
            self._insert(i, f)
        self.tree.bind("<Button-1>", self._toggle_click)
        self.tree.bind("<space>", self._toggle_key)

        foot = ttk.Frame(body)
        foot.pack(fill="x")
        ttk.Button(foot, text="Marcar todos",
                   command=self._all).pack(side="left")
        ttk.Button(foot, text="Desmarcar todos",
                   command=self._none).pack(side="left", padx=(6, 0))
        self._summary = ttk.Label(foot, text="", foreground="#555")
        self._summary.pack(side="left", padx=(12, 0))
        ttk.Button(foot, text="Cancelar",
                   command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(foot, text="Aplicar",
                   command=self._apply).pack(side="right")
        self.bind("<Escape>", lambda e: self.destroy())
        self._refresh_summary()

    def _insert(self, i: int, f: dict):
        path = str((f or {}).get("path") or "?")
        try:
            size = int((f or {}).get("bytes") or 0)
        except (TypeError, ValueError):
            size = 0
        self.tree.insert("", "end", iid=str(i),
                         values=("☑" if i in self._sel else "☐", path,
                                 human(size)))

    def _refresh_row(self, i: int):
        self.tree.set(str(i), "sel",
                      "☑" if i in self._sel else "☐")

    def _refresh_summary(self):
        from minidm.torrent import selected_bytes

        # no diálogo, conjunto vazio = NADA marcado (não "todos")
        total = (selected_bytes(self._files, sorted(self._sel))
                 if self._sel else 0)
        self._summary.configure(
            text=f"{len(self._sel)} de {len(self._files)} arquivo(s)"
                 f" — {human(total)}")

    def _toggle(self, i: int):
        if i in self._sel:
            self._sel.discard(i)
        else:
            self._sel.add(i)
        self._refresh_row(i)
        self._refresh_summary()

    def _toggle_click(self, event):
        iid = self.tree.identify_row(event.y)
        if iid:
            self._toggle(int(iid))
            return "break"
        return None

    def _toggle_key(self, _event):
        sel = self.tree.selection()
        if sel:
            self._toggle(int(sel[0]))
        return "break"

    def _all(self):
        self._sel = set(range(1, len(self._files) + 1))
        for i in self._sel:
            self._refresh_row(i)
        self._refresh_summary()

    def _none(self):
        self._sel.clear()
        for i in range(1, len(self._files) + 1):
            self._refresh_row(i)
        self._refresh_summary()

    def _apply(self):
        if not self._sel:
            if not messagebox.askyesno(
                    "Arquivos do torrent",
                    "Nenhum arquivo marcado — nada seria baixado.\n"
                    "Marcar todos?", parent=self):
                return
            self._all()
        # todos marcados = seleção vazia (o padrão do aria2; não grava
        # uma lista enorme no .meta.json)
        escolha = ([] if len(self._sel) == len(self._files)
                   else sorted(self._sel))
        try:
            self._app.sched.select_torrent_files(self._task.id, escolha)
        except Exception as e:
            messagebox.showerror("Arquivos do torrent",
                                 f"Não deu para aplicar: {e}", parent=self)
            return
        self.destroy()


# ------------------------------------------------------------- DetailsDialog
class DetailsDialog(tk.Toplevel):
    """Propriedades ricas de uma tarefa (estilo IDM).

    Aceita um dict do `snapshot()` (rico) e/ou a `Task` (para os segmentos).
    Campos ausentes são simplesmente omitidos.
    """

    def __init__(self, parent, task: Task, row: dict | None = None):
        super().__init__(parent)
        row = row or {}
        self._parent_app = parent      # p/ consultar o snapshot ao vivo
        self._task_id = task.id
        self._live: dict[str, ttk.Label] = {}   # campos que mudam sozinhos
        title = row.get("page_title") or task.page_title or task.filename
        self.title(f"Propriedades — {title}")
        self.geometry("660x520")
        self.transient(parent)

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        info = ttk.LabelFrame(body, text="Tarefa", padding=10)
        info.pack(fill="x")

        kind = row.get("kind", task.kind)
        kind_pt = {"hls": "vídeo (HLS)", "dash": "vídeo (DASH)",
                   "file": "arquivo"}.get(kind, kind)
        lines = [
            ("ID", task.id),
            ("Página", row.get("page_title") or task.page_title or "—"),
            ("Categoria", row.get("category", task.category) or "—"),
            ("Qualidade", row.get("quality_label") or task.quality_label or "—"),
            ("Perfil", row.get("profile") or task.profile or "—"),
            ("Tipo", kind_pt),
            ("URL", task.url),
            ("Origem", row.get("origin_url") or task.origin_url or "—"),
            ("Mirrors", "\n".join(task.mirrors) or "—"),
            ("Destino", task.final_path),
            ("Estado", STATE_PT.get(task.state, task.state)),
            ("Tamanho", human(task.total_size)),
            ("Recebido", f"{human(task.received)} "
                         f"({task.progress*100:.1f}%)"),
            ("Velocidade", f"{human(int(row.get('speed') or 0))}/s"
             if row.get("speed") else "—"),
            ("Tempo restante",
             eta(task.received, task.total_size, row.get("speed") or 0.0)
             if row else "—"),
            ("Segmentos", f"{sum(1 for s in task.segments if s.done)} / "
                          f"{len(task.segments)}"),
            ("SHA-256", task.sha256 or "—"),
            ("Checksum remoto",
             {True: "OK", False: "DIVERGE",
              None: "—"}.get(task.checksum_ok, "—")),
            ("Assinatura", f"{task.signature_status or '—'}"
                           + (f"\n{task.signature_signer}"
                              if task.signature_signer else "")),
            ("Erro", task.error or "—"),
        ]
        r = 0
        live_keys = ("Estado", "Tamanho", "Recebido", "Velocidade",
                     "Tempo restante", "Segmentos")
        for k, v in lines:
            if v in (None, "", "—") and k in ("Página", "Categoria",
                                              "Qualidade", "Perfil", "Origem"):
                continue      # não polui com campos vazios
            ttk.Label(info, text=f"{k}:", foreground="#555").grid(
                row=r, column=0, sticky="nw", pady=(0, 4))
            lbl = ttk.Label(info, text=str(v), wraplength=500)
            lbl.grid(row=r, column=1, sticky="w", pady=(0, 4), padx=(10, 0))
            if k in live_keys:
                self._live[k] = lbl
            r += 1
        info.columnconfigure(1, weight=1)

        if task.segments:
            segf = ttk.LabelFrame(body, text="Segmentos", padding=10)
            segf.pack(fill="both", expand=True, pady=(10, 0))
            txt = tk.Text(segf, height=8, font=("Consolas", 9))
            txt.pack(fill="both", expand=True)
            for i, s in enumerate(task.segments):
                pct = s.received / s.total * 100 if s.total else 100
                txt.insert(
                    "end",
                    f"seg {i:02d}  {s.start:>10}-{s.end:<10}  "
                    f"{human(s.received):>10}/{human(s.total):<10}  "
                    f"{pct:5.1f}%  {'OK' if s.done else ''}\n")
            txt.configure(state="disabled")

        ttk.Button(body, text="Fechar", command=self.destroy).pack(
            anchor="e", pady=(10, 0))

        # ---- atualização AO VIVO: estado/velocidade/ETA mudam sozinhos
        self._live_timer = self.after(500, self._live_tick)

    def destroy(self):
        """Fecha cancelando o timer ao vivo (sem lixo no Tcl)."""
        tid = getattr(self, "_live_timer", None)
        if tid:
            try:
                self.after_cancel(tid)
            except tk.TclError:
                pass
        super().destroy()

    def _live_tick(self):
        """Repinta os campos dinâmicos a cada 500 ms enquanto aberto."""
        if not self.winfo_exists():
            return
        app = self._parent_app
        row = None
        try:
            # cache da produtora da snapshot (sem lock — o popup repinta
            # a cada 500 ms e nunca pode congelar a thread da UI)
            for r in app._snap_last:
                if r["id"] == self._task_id:
                    row = r
                    break
        except Exception:                      # noqa: BLE001 — janela viva
            row = None
        if row is None:
            # tarefa saiu da fila: para o loop (ou atualiza como removida)
            if "Estado" in self._live:
                self._live["Estado"].configure(text="removida")
            self._live_timer = self.after(1000, self._live_tick)
            return
        speed = row.get("speed") or 0.0
        total, recv = row.get("total"), row.get("received") or 0
        if "Estado" in self._live:
            self._live["Estado"].configure(
                text=STATE_PT.get(row["state"], row["state"]))
        if "Tamanho" in self._live:
            self._live["Tamanho"].configure(text=human(total))
        if "Recebido" in self._live:
            pct = (row.get("progress") or 0.0) * 100
            self._live["Recebido"].configure(
                text=f"{human(recv)} ({pct:.1f}%)")
        if "Velocidade" in self._live:
            self._live["Velocidade"].configure(
                text=f"{human(int(speed))}/s" if speed else "—")
        if "Tempo restante" in self._live:
            self._live["Tempo restante"].configure(
                text=eta(recv, total, speed))
        if "Segmentos" in self._live and row.get("segments_total"):
            self._live["Segmentos"].configure(
                text=f"{row.get('segments_done') or 0} / "
                     f"{row['segments_total']}")
        self._live_timer = self.after(500, self._live_tick)


def kind_badge(r: dict) -> str:
    """Rótulo curto de tipo/qualidade (estilo IDM): 1080p, HLS, DASH, mp3…"""
    q = (r.get("quality_label") or "").strip()
    kind = (r.get("kind") or "file").lower()
    prefix = {"hls": "HLS", "dash": "DASH"}.get(kind, "")
    if q:
        return f"{prefix} {q}".strip()
    if kind in ("hls", "dash"):
        return prefix
    # arquivo direto: acha o tipo pela extensão
    name = (r.get("filename") or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return ext.upper() if ext else "arq"


def _best_playable(res: dict) -> tuple[str, dict] | None:
    """Escolhe a melhor qualidade reproduzível para o preview.

    Prefere a de maior resolução/banda. Para HLS/DASH devolve o próprio
    manifesto (o media source do navegador/ffmpeg resolve); para arquivo
    direto, o URL. Ignora faixas de áudio puro se houver vídeo.
    """
    quals = res.get("qualities") or []
    if not quals:
        return None

    def score(q):
        r = q.get("resolution") or ""
        if isinstance(r, str) and "x" in r:
            try:
                w, h = r.split("x", 1)
                px = int(w) * int(h)
            except ValueError:
                px = 0
        elif isinstance(r, (list, tuple)) and len(r) == 2:
            px = r[0] * r[1]
        else:
            px = q.get("height") or 0
        b = q.get("bandwidth") or 0
        pen = -1 if q.get("audio_only") else 0
        return (pen, px, b)

    q = max(quals, key=score)
    return q.get("url", ""), q


class MediaPreviewDialog(tk.Toplevel):
    """Visualizador de mídia embutido (estilo IDM "Play").

    Mostra um player, lista as qualidades e deixa escolher. Conteúdo com
    DRM (Widevine/FairPlay/PlayReady) é apenas detectado e recusado — não
    é possível baixar (DMCA §1201 / Lei 9.610).
    """

    def __init__(self, parent, url: str, config: AppConfig,
                 on_add=None):
        super().__init__(parent)
        self.title("Visualizador de mídia")
        self.geometry("720x560")
        self.transient(parent)
        self._url = url
        self._cfg = config
        self._on_add = on_add
        self._res = None

        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)

        # ---- barra de URL + analisar
        top = ttk.Frame(body)
        top.pack(fill="x")
        self.var_url = tk.StringVar(value=url)
        ttk.Entry(top, textvariable=self.var_url).pack(
            side="left", fill="x", expand=True)
        self.btn_analyze = ttk.Button(top, text="Analisar",
                                      command=self._analyze)
        self.btn_analyze.pack(side="left", padx=(6, 0))

        # ---- área do player (container p/ o tkvideo/ffmpeg)
        self.player_host = tk.Frame(body, bg="#000", height=300)
        self.player_host.pack(fill="both", expand=False, pady=(10, 6))
        self.player_host.pack_propagate(False)
        self._player = None

        # ---- informativo (duração, tipo, criptografia)
        self.var_info = tk.StringVar(value="Clique em Analisar p/ carregar.")
        ttk.Label(body, textvariable=self.var_info, foreground="#555"
                  ).pack(anchor="w")

        # ---- lista de qualidades
        qf = ttk.LabelFrame(body, text="Qualidades", padding=6)
        qf.pack(fill="both", expand=True, pady=(8, 0))
        self.q_list = tk.Listbox(qf, exportselection=False, height=6,
                                 font=("Segoe UI", 10))
        self.q_list.pack(side="left", fill="both", expand=True)
        qs = ttk.Scrollbar(qf, orient="vertical", command=self.q_list.yview)
        self.q_list.configure(yscrollcommand=qs.set)
        qs.pack(side="right", fill="y")

        # ---- botões
        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="Fechar", command=self.destroy).pack(
            side="right", padx=(6, 0))
        self.btn_add = ttk.Button(btns, text="Baixar…", state="disabled",
                                  command=self._add)
        self.btn_add.pack(side="right")

        self.bind("<Escape>", lambda e: self.destroy())

    # ------------------------------------------------------------------ ações
    def _analyze(self):
        url = self.var_url.get().strip()
        if not url:
            return
        self.btn_analyze.configure(state="disabled")
        self.var_info.set("analisando…")
        self.update_idletasks()

        def _worker():
            from minidm.media import analyze

            try:
                res = analyze(url, user_agent=self._cfg.user_agent,
                              cookie=self._cfg.cookie, proxy=self._cfg.proxy,
                              use_ytdlp=True)
            except Exception as e:      # rede/parser: mostra o erro
                res = {"ok": False, "error": str(e)}
            self.after(0, lambda: self._finish_analyze(res))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_analyze(self, res: dict):
        self.btn_analyze.configure(state="normal")
        self._res = res
        if not res.get("ok"):
            if res.get("drm"):
                self.var_info.set(
                    f"DRM ({res['drm']}): conteúdo protegido — "
                    "não é possível baixar.")
                self.btn_add.configure(state="disabled")
            else:
                self.var_info.set(f"falha: {res.get('error')}")
            self._clear_quality()
            return

        dur = res.get("duration")
        kind = res.get("kind", "file")
        enc = "  ·  criptografado (AES-128)" if res.get("encrypted") else ""
        live = "  ·  AO VIVO" if res.get("live") else ""
        dur_s = f"{int(dur//60)}:{int(dur%60):02d}" if dur else "—"
        self.var_info.set(f"tipo {kind}  ·  duração {dur_s}{enc}{live}")

        # preenche a lista de qualidades
        self._clear_quality()
        for q in res.get("qualities") or []:
            lbl = q.get("label") or "—"
            bw = (f"  {q['bandwidth']/1e6:.1f} Mbps"
                  if q.get("bandwidth") else "")
            self.q_list.insert("end", f"{lbl}{bw}")
        if res.get("qualities"):
            self.q_list.selection_set(0)
        self.btn_add.configure(state="normal")
        self._start_preview(res)

    def _clear_quality(self):
        self.q_list.delete(0, "end")

    def _start_preview(self, res: dict):
        """Tenta reproduzir a melhor qualidade; se não der, só lista."""
        best = _best_playable(res)
        if not best:
            return
        play_url, q = best
        try:
            from minidm.player import play_in_frame

            self._player = play_in_frame(self.player_host, play_url,
                                         referer=self._url,
                                         user_agent=self._cfg.user_agent,
                                         proxy=self._cfg.proxy)
        except Exception as e:      # player indisponível: segue sem preview
            self._show_placeholder(f"preview indisponível ({e})")

    def _show_placeholder(self, msg: str):
        for w in self.player_host.winfo_children():
            w.destroy()
        ttk.Label(self.player_host, text=msg, foreground="#aaa",
                  background="#000", wraplength=600).pack(
            expand=True)

    def _add(self):
        if not (self._res and self._res.get("ok")):
            return
        idx = self.q_list.curselection()
        idx = idx[0] if idx else 0
        quals = self._res.get("qualities") or []
        if not (0 <= idx < len(quals)):
            return
        if self._on_add:
            self._on_add(self.var_url.get().strip(), quals[idx], self._res)
        self.destroy()


def main() -> int:
    app = MinidmApp()
    app.setup_tray()          # bandeja Windows: fechar some p/ a bandeja
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
