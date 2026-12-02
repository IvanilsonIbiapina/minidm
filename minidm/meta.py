"""Modelos de dados do minidm e persistência em JSON."""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Optional


class TaskState:
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    DONE = "done"
    ERROR = "error"


@dataclass
class Segment:
    """Fatia do arquivo: [start, end] inclusivo, já recebido `received` bytes."""

    start: int
    end: int
    received: int = 0

    @property
    def total(self) -> int:
        return self.end - self.start + 1

    @property
    def done(self) -> bool:
        return self.received >= self.total


@dataclass
class Task:
    url: str
    dest_dir: str
    filename: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    state: str = TaskState.QUEUED
    total_size: Optional[int] = None
    accept_ranges: bool = False
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    segments: list[Segment] = field(default_factory=list)
    sha256: Optional[str] = None
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    # ---- v2
    mirrors: list[str] = field(default_factory=list)
    proxy: str = ""
    user_agent: str = ""
    cookie: str = ""
    expected_sha256: Optional[str] = None
    remote_sha256: Optional[str] = None
    remote_md5: Optional[str] = None
    checksum_ok: Optional[bool] = None
    signature_status: Optional[str] = None
    signature_signer: Optional[str] = None
    attempts: int = 0
    # ---- v3 (captura de vídeo estilo IDM)
    kind: str = "file"               # "file" | "hls" | "dash"
    referer: str = ""                # página de origem (muitos CDNs exigem)
    stream: Optional[dict] = None    # plano de segmentos do stream (resume)
    # ---- v4 (nome/origem como o IDM)
    page_title: str = ""             # título da página (melhora o nome)
    quality_label: str = ""          # "1080p", "áudio — pt-BR"…
    origin_url: str = ""             # URL da página (quando difere da mídia)
    # ---- v5 (perfis estilo YT-DLnis)
    profile: str = ""                # nome do perfil usado ("Música"…)
    use_ytdlp_downloader: bool = False   # delegar download ao yt-dlp
    ytdlp_args: list[str] = field(default_factory=list)  # args extras yt-dlp
    # ---- v7 (GUI evoluída: barra lateral de categorias estilo IDM)
    # nome da categoria ("Vídeos", "Músicas"…); "" = sem categoria. Usado só
    # p/ agrupar/exibir na sidebar — a pasta continua vindo de dest_dir.
    category: str = ""
    # ---- v8 (integrações yt-dlp: trecho do vídeo)
    # "MM:SS-MM:SS" ou "HH:MM:SS-HH:MM:SS" = baixar SÓ este trecho
    # (delega ao yt-dlp --download-sections). "" = vídeo inteiro.
    section: str = ""
    # navegador cuja sessão (cookies) esta tarefa deve usar ("chrome"…);
    # "" = usa o `cookies_from_browser` da config. Só a sessão do usuário.
    cookies_from_browser: str = ""
    # ---- v9 (fila por arrasto na GUI)
    # posição na fila (>0 = ranqueada explicitamente pelo usuário; 0 =
    # sem posição definida -> vai depois das ranqueadas, por created_at).
    # O scheduler (_claim) pega a próxima QUEUED em `store.all()`, que
    # ordena por (ranqueada, queue_pos, created_at).
    queue_pos: float = 0.0
    # ---- v6 (fila multi-processo + mux)
    # último instante em que a ESTRUTURA da tarefa mudou (estado, erro…).
    # Progresso NÃO marca — serve só p/ dois processos concorrentes
    # decidirem quem tem a versão mais nova de cada tarefa (ver store.py).
    updated_at: float = 0.0
    # par de áudio separado p/ mux (DASH com faixas separadas / HLS com
    # EXT-X-MEDIA): {"url", "kind", "rep_id"?, "media"?, "video_done"?,
    # "audio_filename"?, "vseg"?, "vbytes"?}. A engine baixa as duas
    # faixas e junta com `ffmpeg -c copy` (ver stream.MuxDownloader).
    mux_audio: Optional[dict] = None
    # ---- v10 (Android: pasta pública)
    # caminho do arquivo na pasta Download/ do SISTEMA depois de
    # publicado (MediaStore); "" = não publicado. dest_dir/filename
    # continuam apontando p/ o arquivo original (interno): as engines
    # reescrevem nele (mux, resume, re-execução) e escrita direta na
    # pasta pública é bloqueada pelo scoped storage. Ver androidpub.py.
    published_path: str = ""

    # ---- v11 (torrent: escolher arquivos antes de baixar)
    # Índices 1-based do `select-file` do aria2 (a lista de arquivos vem
    # dos metadados). [] = todos (o padrão do aria2). Persistido para a
    # retomada e para a UI mostrar o que está marcado.
    select: list[int] = field(default_factory=list)

    # ---------------------------------------------------------------- paths
    @property
    def part_path(self) -> str:
        return os.path.join(self.dest_dir, self.filename + ".part")

    @property
    def final_path(self) -> str:
        return os.path.join(self.dest_dir, self.filename)

    @property
    def meta_path(self) -> str:
        return os.path.join(self.dest_dir, self.filename + ".meta.json")

    @property
    def received(self) -> int:
        if self.stream and isinstance(self.stream, dict):
            # stream: bytes contados no plano de segmentos
            return int(self.stream.get("bytes_done", 0))
        segs = sum(s.received for s in self.segments)
        if segs:
            return segs
        # concluído sem histórico de progresso (tarefas antigas do
        # yt-dlp zeravam o stream ao finalizar): o arquivo está inteiro
        # no disco — o total veio do próprio arquivo no _finalize
        if self.state == TaskState.DONE:
            return int(self.total_size or 0)
        return 0

    @property
    def progress(self) -> float:
        if self.state == TaskState.DONE:
            # concluído é 100% — sem isso a UI mostrava "0%" em tarefas
            # que finalizaram sem stream de progresso salvo
            return 1.0
        if self.stream and isinstance(self.stream, dict):
            done = self.stream.get("segments_done") or 0
            total = self.stream.get("segments_total") or 0
            if total:
                return min(1.0, done / total)
        if not self.total_size:
            return 0.0
        return min(1.0, self.received / self.total_size)

    # -------------------------------------------------------- serialization
    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Task":
        segs = [Segment(**s) for s in d.get("segments", [])]
        known = {f for f in cls.__dataclass_fields__}  # tolera campos extras
        base = {k: v for k, v in d.items() if k in known and k != "segments"}
        t = cls(**base)
        t.segments = segs
        return t

    def save_meta(self) -> None:
        """Grava o estado de progresso ao lado do `.part` (atômico)."""
        os.makedirs(self.dest_dir, exist_ok=True)
        tmp = f"{self.meta_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=1)
        os.replace(tmp, self.meta_path)

    @classmethod
    def load_meta(cls, meta_path: str) -> Optional["Task"]:
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return cls.from_dict(json.load(f))
        except (OSError, ValueError):
            return None

    def drop_meta(self) -> None:
        try:
            os.remove(self.meta_path)
        except OSError:
            pass
