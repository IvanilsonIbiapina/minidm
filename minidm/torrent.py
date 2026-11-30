# -*- coding: utf-8 -*-
"""Downloads torrent via aria2 externo (JSON-RPC em 127.0.0.1).

Bittorrent é um protocolo próprio (DHT, peeração, semente) — mesmo
racional do yt-dlp: chamamos o BINÁRIO (`aria2c`), nunca reimplementamos
nada do protocolo. O aria2c sobe só com RPC (porta livre + token, apenas
localhost) e o downloader acompanha `aria2.tellStatus` (bytes, total,
velocidade) — sem parse de console frágil.

* `--seed-time=0`: baixa e para de semear (previsível, estilo IDM;
  semente contínua é configuração do próprio aria2);
* `--continue=true`: pausa preserva o parcial — ao retomar, re-add da
  mesma URI continua de onde parou (arquivo `.aria2` de controle);
* `--file-allocation=none`: sem pré-alocar (portável em FAT/exFAT).

Interface igual aos outros downloaders: `run()`, `request_stop()`,
`speed_bps()`; erros viram `DownloadError` (o scheduler trata).
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from minidm.deps import aria2_bin, hidden_kwargs
from minidm.downloader import DownloadError
from minidm.meta import Task, TaskState

# frequência do tellStatus = frequência do save de progresso (a UI
# faz polling de 1 s — não vale gravar mais rápido que isso)
POLL_SECONDS = 1.0
# subida do RPC: 40 tentativas × 0,25 s = 10 s
BOOT_TRIES = 40
BOOT_DELAY = 0.25
# watchdog dos METADADOS (magnet sem totalLength): sem peers o aria2
# espera para sempre em 0% — DHT/UDP bloqueado pelo firewall ou
# torrent sem sementes. Depois de META_TIMEOUT s viramos erro com a
# instrução em vez de congelar a tarefa em "resolvendo metadados…"
META_TIMEOUT = 120.0

# RPC tolerante a engasgo: quando o aria2 está gravando um pacote grande
# (ou bate em disco cheio) o servidor JSON-RPC pode ficar mudo por ~15 s.
# Antes, um único timeout de 5 s matava a tarefa como "torrent falhou:
# timed out". Leituras (tellStatus/getFiles/getVersion) são repetidas;
# addUri/addTorrent NÃO (repetir poderia duplicar o download).
RPC_TRIES = 3
RPC_RETRY_DELAY = 1.0
_RPC_RETRY = {"aria2.tellStatus", "aria2.getFiles", "aria2.getVersion"}

# folga mínima exigida além dos bytes que faltam (metadados do aria2,
# .aria2 de controle e fragmentação do sistema de arquivos)
SPACE_MARGIN = 64 * 1024 * 1024

_MAGNET_BTIH = re.compile(r"xt=urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})",
                          re.IGNORECASE)


def is_torrent_url(url: str) -> bool:
    """`magnet:?xt=…` ou URL http(s) apontando para um `.torrent`."""
    u = (url or "").strip().lower()
    if u.startswith("magnet:?"):
        return True
    return u.split("?")[0].endswith(".torrent")


def torrent_name(url: str) -> str:
    """Nome provisório da tarefa (o aria2 entrega o nome real no fim)."""
    m = _MAGNET_BTIH.search(url or "")
    if m:
        return f"torrent-{m.group(1)[:8].lower()}"
    base = os.path.basename((url or "").split("?")[0])
    return base or "torrent"


def _magnet_dn(url: str) -> str:
    """`dn=` do magnet: o nome que o LINK promete (display name).

    No protocolo `dn` é só sugestão de exibição — a verdade é o
    `info.name` vindo dos metadados do torrent. Se os dois divergem,
    mostramos o nome real e avisamos em vez de prometer o do link.
    """
    u = url or ""
    if not u.lower().startswith("magnet:"):
        return ""
    try:
        query = urlsplit(u).query
        return (parse_qs(query).get("dn") or [""])[0].strip()
    except ValueError:
        return ""


def _gib(n: float) -> str:
    """Tamanho legível p/ as mensagens de espaço (2 casas, base 1024)."""
    return f"{n / 2 ** 30:.2f} GiB"


class TorrentDownloader:
    """Roda o `aria2c` com RPC e espelha o progresso na task."""

    def __init__(self, task: Task, config=None,
                 on_progress=None, stop: Optional[threading.Event] = None,
                 **_kw):
        self.task = task
        self.config = config
        self.on_progress = on_progress
        self.stop = stop or threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._port = 0
        self._token = secrets.token_hex(16)
        self._gid: Optional[str] = None
        self._speed = 0.0
        self._speed_ts = 0.0
        self._total = 0
        self._files_done = False      # lista de arquivos já pedida 1×
        self._space_ok = False        # espaço conferido p/ este gid

    # ------------------------------------------------------------------ RPC
    def _rpc(self, method: str, params: Optional[list] = None,
             timeout: float = 5.0) -> Any:
        """Chama o aria2 (JSON-RPC sobre HTTP) com o token da sessão.

        Leituras repetem em timeout/conexão perdida: o aria2 fica mudo
        enquanto grava um pacote grande (ou tenta gravar em disco cheio)
        e uma tarefa de 112 GiB não pode morrer por um engasgo de 15 s.
        """
        attempts = RPC_TRIES if method in _RPC_RETRY else 1
        last: Optional[Exception] = None
        for tentativa in range(attempts):
            payload = json.dumps({
                "jsonrpc": "2.0", "id": "minidm",
                "method": method,
                "params": [f"token:{self._token}"] + list(params or []),
            }).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{self._port}/jsonrpc", data=payload,
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read() or b"{}")
            except (OSError, ValueError) as e:
                last = e
                if tentativa + 1 < attempts and not self.stop.is_set():
                    time.sleep(RPC_RETRY_DELAY)
                    continue
                break
            if "error" in data and data["error"] is not None:
                err = data["error"]
                msg = (err.get("message") if isinstance(err, dict)
                       else str(err)) or "erro desconhecido"
                raise DownloadError(f"aria2: {msg}")
            return data.get("result")
        raise DownloadError(
            f"aria2 não respondeu ({last}) — o download pode ser "
            "retomado quando ele voltar")

    def _boot(self) -> None:
        """Sobe o aria2c só com RPC local e espera o socket responder."""
        bin_ = aria2_bin()
        if not bin_:
            raise DownloadError(
                "aria2 não encontrado — instale com `winget install "
                "aria2.aria2` (Windows), `apt install aria2` (Linux), "
                "`brew install aria2` (macOS) ou defina MINIDM_ARIA2")
        t = self.task
        dest = os.path.abspath(t.dest_dir or ".")
        os.makedirs(dest, exist_ok=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))       # porta livre = sem colisão
            self._port = s.getsockname()[1]
        cmd = [bin_,
               "--enable-rpc",
               f"--rpc-listen-port={self._port}",
               f"--rpc-secret={self._token}",
               "--rpc-listen-all=false",   # só 127.0.0.1
               "--dir=" + dest,
               "--seed-time=0",
               "--continue=true",
               "--file-allocation=none",
               "--summary-interval=0",     # sem resumo no console
               "--console-log-level=warn",
               "--bt-max-peers=64",
               "-j", "4"]
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
            **hidden_kwargs())
        for _ in range(BOOT_TRIES):
            if self.stop.is_set():
                raise DownloadError("interrompido (antes de baixar)")
            try:
                # `aria2.getVersion` (e NÃO `system.getVersion`): builds
                # reais do aria2 (ex.: winget 1.37.0) só publicam o
                # prefixo `aria2.` — system.* tem só multicall/listMethods/
                # listNotifications. O nome errado dava "No such method"
                # 40x e o boot abortava com "RPC não abriu em 10 s".
                self._rpc("aria2.getVersion", timeout=1.0)
                return
            except Exception:
                if self._proc.poll() is not None:
                    raise DownloadError(
                        f"aria2 saiu na subida (código "
                        f"{self._proc.returncode})")
                time.sleep(BOOT_DELAY)
        raise DownloadError("aria2 não abriu o RPC local em 10 s")

    def _add(self) -> str:
        """Adiciona a URI/torrent à sessão do aria2; devolve o gid."""
        t = self.task
        if t.url.lower().startswith("magnet:"):
            gids = self._rpc("aria2.addUri", [[t.url]], timeout=15.0)
        else:
            # URL de .torrent: baixa os bytes e entrega via addTorrent
            # (addUri num .torrent baixaria o próprio arquivo .torrent);
            # o TOKEN já entra no _rpc — mandar None junto virava
            # [token, null, b64, []] e o aria2 real 1.37.0 respondia
            # HTTP 400 em todo .torrent. Forma certa: [b64, uris]
            raw = self._torrent_bytes(t.url)
            gids = self._rpc("aria2.addTorrent", [raw, []],
                             timeout=15.0)
        gid = gids[0] if isinstance(gids, list) else gids
        return str(gid)

    @staticmethod
    def _torrent_bytes(url: str) -> str:
        """Baixa o `.torrent` e devolve em base64 (formato do addTorrent)."""
        req = urllib.request.Request(url, headers={"User-Agent": "minidm"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
        except (OSError, ValueError) as e:
            raise DownloadError(f"falha ao baixar o .torrent: {e}") from e
        if b"announce" not in data[:8192]:
            raise DownloadError("a URL não devolveu um arquivo "
                                ".torrent válido (HTML de erro?)")
        return base64.b64encode(data).decode("ascii")

    # ------------------------------------------------------------------ run
    def run(self) -> Task:
        t = self.task
        t.state = TaskState.DOWNLOADING
        t.error = None
        try:
            self._boot()
            self._gid = self._add()
            self._watch()
            self._finish()
        except DownloadError as e:
            if t.state != TaskState.PAUSED:
                t.state = TaskState.ERROR
                if not t.error:
                    t.error = str(e)
            t.save_meta()
            raise
        except Exception as e:            # nunca escapa outra exceção
            t.state = TaskState.ERROR
            t.error = f"torrent falhou: {e}"
            t.save_meta()
            raise DownloadError(t.error) from e
        finally:
            self._stop_aria2()
        return t

    def request_stop(self) -> None:
        self.stop.set()

    def speed_bps(self, window: float = 5.0) -> float:
        # o aria2 reporta a velocidade instantânea no tellStatus
        if time.monotonic() - self._speed_ts <= 10.0:
            return self._speed
        return 0.0

    # --------------------------------------------------------------- watch
    def _require_space(self, need: int, dest: str) -> None:
        """Falha ANTES de o aria2 encher o disco.

        Sem esta checagem o aria2 tenta estender uma ISO de 112 GiB com
        66 GiB livres: o RPC fica mudo tentando gravar e a tarefa morria
        como "torrent falhou: timed out" (bug real). `need` = bytes que
        ainda faltam (total - já baixado).
        """
        try:
            free = shutil.disk_usage(dest).free
        except OSError:
            return          # não deu p/ medir: não bloqueia o download
        if need + SPACE_MARGIN > free:
            falta = need + SPACE_MARGIN - free
            raise DownloadError(
                f"espaço insuficiente: o torrent precisa de {_gib(need)} "
                f"e só há {_gib(free)} livres em {dest} (faltam "
                f"{_gib(falta)}). Libere espaço ou escolha outra pasta "
                "de destino")

    def _load_files(self) -> list:
        """Lista de arquivos do torrent (`aria2.getFiles`), uma única vez.

        Caminho relativo à pasta de destino (é o que a UI mostra: o
        pacote tem N arquivos, não "um arquivo só") + tamanho de cada
        um. Falha aqui é opcional: não pode derrubar o download.
        """
        try:
            raw = self._rpc("aria2.getFiles", [self._gid], timeout=10.0) or []
        except Exception:
            return []
        dest = os.path.abspath(self.task.dest_dir or ".")
        out = []
        for f in raw:
            p = (f or {}).get("path") or ""
            if not p:
                continue
            rel = os.path.relpath(p, dest)
            if rel.startswith(".."):
                rel = os.path.basename(p)
            try:
                size = int((f or {}).get("length") or 0)
            except (TypeError, ValueError):
                size = 0
            out.append({"path": rel.replace(os.sep, "/"), "bytes": size})
        return out

    def _watch(self) -> None:
        """Polling do tellStatus: espelha bytes/total/velocidade na task."""
        t = self.task
        dest = os.path.abspath(t.dest_dir or ".")
        last_save = 0.0
        meta_since: Optional[float] = None   # 1º poll sem totalLength
        while True:
            if self.stop.is_set():
                self._remove_current()
                t.state = TaskState.PAUSED
                t.save_meta()
                raise DownloadError("interrompido (progresso salvo)")
            # timeout maior que o padrão: gravar pacotes grandes (ou
            # disco cheio) deixa o aria2 mudo por ~15 s — o `_rpc` ainda
            # repete, então a tarefa não morre num engasgo passageiro
            st = self._rpc("aria2.tellStatus", [self._gid], timeout=10.0)
            # magnet: o aria2 baixa o METADADO num gid próprio e, quando
            # ele conclui, aponta o torrent real em `followedBy`. Sem
            # seguir esse gid a task "concluía" no fim do metadado
            # (bug real: DONE com 145.011 B, nome provisório e nenhum
            # arquivo — o torrent de 112,79 GiB nunca começava).
            seguidos = st.get("followedBy")
            novo_gid = (str(seguidos[0])
                        if isinstance(seguidos, list) and seguidos else "")
            if novo_gid and novo_gid != self._gid:
                self._gid = novo_gid
                # tudo que foi medido no metadado não vale para o torrent:
                # recarrega a lista de arquivos e zera total/stream/nota
                self._files_done = False
                self._total = 0
                self._space_ok = False
                t.total_size = 0
                t.stream = {}
                meta_since = None
                continue
            status = str(st.get("status") or "")
            done = int(st.get("completedLength") or 0)
            total = int(st.get("totalLength") or 0)
            try:
                self._speed = float(st.get("downloadSpeed") or 0)
            except (TypeError, ValueError):
                self._speed = 0.0
            self._speed_ts = time.monotonic()
            now = time.monotonic()
            # nome real assim que o aria2 conhece os metadados (o nome
            # provisório é torrent-<hash> — a UI passa a mostrar o título)
            nome = ((st.get("bittorrent") or {}).get("info") or {}) \
                .get("name")
            if isinstance(nome, str) and nome:
                t.filename = nome
            # stream ACUMULADO (antes era recriado do zero a cada poll e
            # perdia files/warn/note gravados na varredura anterior)
            st_dict = dict(t.stream) if isinstance(t.stream, dict) else {}
            if total:
                if not self._space_ok:
                    self._space_ok = True
                    self._require_space(max(0, total - done), dest)
                self._total = total
                t.total_size = total
                st_dict.update({"bytes_done": done,
                                "segments_total": 100,
                                "segments_done": int(done * 100 / total)})
                st_dict.pop("note", None)    # metadados chegaram
                meta_since = None
            else:
                # magnet ainda resolve os metadados (infohash -> nome)
                if meta_since is None:
                    meta_since = now
                elapsed = now - meta_since
                st_dict["note"] = ("torrent: resolvendo metadados… "
                                   f"({int(elapsed)}s)")
            # lista de arquivos + aviso dn≠info.name: 1× só, quando o
            # aria2 já conhece o conteúdo (nome OU total = metadados ok)
            if not self._files_done and (nome or total):
                self._files_done = True
                files = self._load_files()
                if files:
                    st_dict["files"] = files
                dn = _magnet_dn(t.url)
                if dn and nome and dn != nome:
                    st_dict["warn"] = (f"o link promete «{dn}» mas o "
                                       f"torrent entrega «{nome}»")
            t.stream = st_dict
            if now - last_save >= POLL_SECONDS:
                t.save_meta()
                if self.on_progress:
                    self.on_progress(t)
                last_save = now
            if status == "complete":
                return
            if status in ("error", "removed"):
                msg = st.get("errorMessage") or "falha no torrent"
                raise DownloadError(f"torrent: {msg}")
            # watchdog: metadados que nunca chegam = sem peers (DHT/UDP
            # bloqueado pelo firewall/VPN ou torrent sem sementes) —
            # erro acionável em vez de esperar para sempre em 0%
            if meta_since is not None and now - meta_since > META_TIMEOUT:
                raise DownloadError(
                    f"torrent: metadados não resolveram em "
                    f"{int(META_TIMEOUT)} s — sem peers? DHT/UDP "
                    "bloqueado pelo firewall/VPN ou torrent sem "
                    "sementes; libere o aria2c no firewall ou tente "
                    "outro link")
            time.sleep(POLL_SECONDS)

    def _finish(self) -> None:
        """Conclui a task com o arquivo real entregue pelo aria2."""
        t = self.task
        st = self._rpc("aria2.tellStatus",
                       [self._gid, ["files", "completedLength"]], timeout=10.0)
        # torrent multi-file: o MAIOR arquivo vira o nome exibido/publicado
        # (o resto fica ao lado, na mesma pasta que o aria2 usou)
        dest = os.path.abspath(t.dest_dir or ".")
        best, best_size = None, -1
        for f in st.get("files") or []:
            p = f.get("path") or ""
            if not p or not os.path.isfile(p):
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            if size > best_size:
                best, best_size = p, size
        if best:
            rel = os.path.relpath(best, dest)
            t.filename = rel if not rel.startswith("..") \
                else os.path.basename(best)
        total = self._total or t.total_size or best_size or 0
        t.total_size = total
        # preserva a lista de arquivos e o aviso dn≠nome coletados no
        # watch (o resto do stream é do download em si e zera aqui)
        prev = t.stream if isinstance(t.stream, dict) else {}
        novo = {k: prev[k] for k in ("files", "warn") if k in prev}
        novo["bytes_done"] = total
        t.stream = novo
        t.state = TaskState.DONE
        t.finished_at = time.time()
        t.save_meta()

    # ------------------------------------------------------------- teardown
    def _remove_current(self) -> None:
        """Pausa: tira o gid do aria2 (o parcial fica p/ retomar)."""
        if not self._gid:
            return
        try:
            self._rpc("aria2.forceRemove", [self._gid], timeout=3.0)
        except Exception:
            pass

    def _stop_aria2(self) -> None:
        """Desliga o aria2 DESTA task (RPC primeiro, kill como fallback)."""
        proc, self._proc = self._proc, None
        if not proc:
            return
        if self._port and proc.poll() is None:
            try:
                # mesmo caso do boot: o método real é `aria2.shutdown`
                # (system.shutdown não existe nos builds oficiais)
                self._rpc("aria2.shutdown", timeout=3.0)
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
                return
            except Exception:
                pass
        try:
            proc.kill()
        except OSError:
            pass
