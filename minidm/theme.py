"""Paletas de tema da GUI (claro/escuro) — um único lugar com as cores.

`gui.py` lê o `Palette` escolhido e aplica via `ttk.Style` + tags do
Treeview (listras odd/even + realce de hover) + widgets `tk` puros
(Listbox/fundo de janela). Trocar o tema em tempo de execução é só
reaplicar (`MinidmApp._apply_theme`).

Contraste: os pares de texto dos DOIS temas ficam em ≥4.5:1 (WCAG 2.1
AA, luminância relativa) sobre qualquer fundo da paleta — inclusive
`select_bg`. No claro o texto dos toasts é branco; no escuro as cores de
toast são claras, então `gui._toast` usa texto escuro ali. `accent` do
escuro só aparece como FUNDURA (barra de progresso, botão ativo, toast)
— ≥3:1 contra os vizinhos — porque o texto azul é `accent_dark`.

`resolve("auto")` hoje cai no claro (deteccao de tema do SO pode entrar
depois); nome desconhecido também cai no claro — a GUI nunca fica sem
paleta.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    name: str
    window: str          # fundo da janela
    frame: str           # toolbar/sidebar/barra de status
    surface: str         # painéis/dialogs
    text: str            # texto principal
    text_dim: str        # texto secundário/rótulos
    accent: str          # azul de progresso/links
    accent_dark: str     # azul para texto sobre claro
    success: str
    warn: str
    error: str
    row_even: str        # listra par do Treeview
    row_odd: str         # listra ímpar do Treeview
    hover_even: str      # realce de hover da listra par (mesma família)
    hover_odd: str       # realce de hover da listra ímpar
    heading_bg: str
    heading_fg: str
    entry_bg: str
    entry_fg: str
    list_bg: str
    list_fg: str
    select_bg: str
    progress_trough: str
    border: str


LIGHT = Palette(
    name="light",
    window="#f0f2f5", frame="#e8eaee", surface="#ffffff",
    text="#1b1d21", text_dim="#5f6470",
    # azul/verde/âmbar escurecidos p/ ≥4.5:1 (WCAG) sobre TODOS os fundos
    # claros — inclusive select_bg (#cfe4f7) e o texto branco dos toasts
    accent="#0866b3", accent_dark="#0a67ae",
    success="#167332", warn="#8c5900", error="#c02020",
    row_even="#ffffff", row_odd="#f2f5f9",
    hover_even="#e9f3fb", hover_odd="#e2edf8",
    heading_bg="#e8eaee", heading_fg="#3a3d44",
    entry_bg="#ffffff", entry_fg="#1b1d21",
    list_bg="#f7f8fa", list_fg="#1b1d21", select_bg="#cfe4f7",
    progress_trough="#d7dbe2", border="#c9ced6",
)

# cinza/azul/verde/âmbar/vermelho CLAREADOS p/ ≥4.5:1 (WCAG) sobre todos
# os fundos escuros — inclusive select_bg (#33465c), o mais claro; mesma
# escala em R/G/B (matiz intacta). Fundos intactos: o tema segue escuro.
DARK = Palette(
    name="dark",
    window="#1e2024", frame="#26292e", surface="#2c3036",
    text="#e7e9ee", text_dim="#adb4c0",
    accent="#3d9be9", accent_dark="#62bbff",
    success="#43cb71", warn="#e9a732", error="#ff9696",
    row_even="#2a2d33", row_odd="#242730",
    hover_even="#2e3845", hover_odd="#2b3544",
    heading_bg="#26292e", heading_fg="#c3c8d2",
    entry_bg="#1a1c20", entry_fg="#e7e9ee",
    list_bg="#24272c", list_fg="#e7e9ee", select_bg="#33465c",
    progress_trough="#3a3e46", border="#3a3e46",
)

THEMES = {"light": LIGHT, "dark": DARK}


def resolve(name: str) -> Palette:
    """Paleta pelo nome ("light"/"dark"/"auto"/desconhecido -> claro)."""
    return THEMES.get((name or "").strip().lower(), LIGHT)


def next_theme(name: str) -> str:
    """Alterna o nome do tema (usado pelo botão da toolbar)."""
    return "dark" if resolve(name).name == "light" else "light"
