"""Interface de linha de comando do minidm (v2)."""

from __future__ import annotations

import argparse
import os
import sys

from minidm import __version__
from minidm.config import AppConfig
from minidm.dashboard import human
from minidm.meta import Task, TaskState
from minidm.profiles import ProfileStore, apply_profile
from minidm.remote import auto_delegate, filename_from
from minidm.store import TaskStore


# ---------------------------------------------------------------- utilitários
def _cfg(args) -> AppConfig:
    # data_dir None/"" → padrão do momento: <flag>/data se há
    # portable.flag, senão ~/.minidm (ver minidm/portable.py)
    cfg = AppConfig.load(getattr(args, "data_dir", None) or None)
    return cfg.apply_flags(args)


def _print_task_line(t: Task) -> None:
    sig = f"  sig={t.signature_status}" if t.signature_status else ""
    chk = {True: "  checksum:ok", False: "  checksum:FALHOU"}.get(t.checksum_ok, "")
    print(f"[{t.id}] {t.state:12} {t.progress*100:5.1f}%  "
          f"{human(t.received):>12}/{human(t.total_size):<12} {t.filename}{chk}{sig}")
    if t.error:
        print(f"         erro: {t.error}")


# ------------------------------------------------------------------- comandos
def cmd_add(args) -> int:
    cfg = _cfg(args)
    # (0) Spotify: recusa ANTES de tudo (streams com DRM próprio) — nada de
    # enfileirar tarefa que o yt-dlp rejeitaria com erro técnico; a mensagem
    # aponta o fluxo legítimo (`minidm spotify <url>`).
    from minidm.spotify import refuse_if_spotify

    for u in args.urls:
        r = refuse_if_spotify(u)
        if r:
            print(r["error"], file=sys.stderr)
            return 2
    # (A) flag --cookies-from-browser sobrepõe a config p/ ESTA execução
    if getattr(args, "cookies_from_browser", ""):
        cfg.cookies_from_browser = args.cookies_from_browser
    store = TaskStore(cfg.data_dir)
    pstore = ProfileStore(cfg.data_dir)
    created = []
    # categoria estilo IDM: define pasta (base+subpasta) e perfil se não pedido
    category = getattr(args, "category", "") or ""
    dest_dir = args.dir or cfg.data_dir
    profile = args.profile or ""
    if category:
        from minidm.categories import (category_folder, ensure_folder,
                                       get_category)

        cat = get_category(category)
        if not cat:
            print(f"categoria desconhecida: {category} "
                  "(use: Vídeos, Torrents, Músicas, Programas, "
                  "Documentos, Imagens, Comprimidos)")
            return 2
        if not args.dir:
            dest_dir = ensure_folder(category_folder(cat, cfg))
        if not profile:
            profile = cat.profile
    # (C) playlist: expande URL de playlist em várias URLs antes do loop
    urls = list(args.urls)
    if getattr(args, "playlist", False):
        from minidm.ytdlp import expand_playlist

        expanded: list[str] = []
        for u in urls:
            try:
                items = expand_playlist(
                    u, limit=cfg.playlist_limit,
                    cookie=args.cookie or cfg.cookie,
                    cookies_from_browser=getattr(args, "cookies_from_browser",
                                                 "") or cfg.cookies_from_browser)
            except RuntimeError as e:
                print(f"playlist {u}: {e}", file=sys.stderr)
                return 2
            if not items:
                print(f"playlist {u}: vazia", file=sys.stderr)
                return 2
            print(f"playlist {u}: {len(items)} item(ns)")
            expanded += [it["url"] for it in items]
        urls = expanded
    from minidm.torrent import is_torrent_url, torrent_name

    for url in urls:
        scheme = url.lower().split(":")[0]
        if is_torrent_url(url):
            kind = "torrent"    # magnet:/URL .torrent -> aria2 externo
        elif scheme in ("ftp", "sftp"):
            kind = "file"      # remoto: streams HLS/DASH são HTTP(S)
        else:
            kind = "hls" if url.lower().split("?")[0].endswith(".m3u8") else (
                "dash" if url.lower().split("?")[0].endswith(".mpd")
                else "file")
        fname = filename_from(url)
        if kind == "torrent" and not fname.endswith(".torrent"):
            # magnet não tem nome no URL: infohash curto até o aria2
            # entregar o nome real dos metadados
            fname = torrent_name(url)
        # magnet/.torrent sem categoria explícita vai p/ a pasta Torrents
        # (mesma ideia das categorias do IDM: não misturar com Vídeos)
        u_category, u_dest = category, dest_dir
        if not u_category and not args.dir and kind == "torrent":
            from minidm.categories import (category_folder, ensure_folder,
                                           get_category)

            u_category = "Torrents"
            u_dest = ensure_folder(
                category_folder(get_category(u_category), cfg))
        task = Task(url=url, dest_dir=u_dest,
                    filename=fname, state=TaskState.QUEUED,
                    kind=kind, referer=args.referer or "",
                    category=u_category,
                    section=getattr(args, "section", "") or "",
                    mirrors=list(args.mirror or []),
                    proxy=args.proxy or "",
                    cookie=args.cookie or "",
                    user_agent=args.user_agent or "",
                    cookies_from_browser=getattr(args, "cookies_from_browser",
                                                 "") or "",
                    expected_sha256=args.sha256)
        # (F) sponsorblock: vai como extra arg do yt-dlp
        if getattr(args, "sponsorblock", ""):
            task.ytdlp_args = (task.ytdlp_args or []) + [
                "--sponsorblock-remove", args.sponsorblock]
        if profile:
            apply_profile(task, pstore, profile,
                          filename_override=args.filename or "",
                          dir_override=args.dir or "",
                          height=getattr(args, "height", None),
                          ext=getattr(args, "ext", "") or "")
        elif args.filename:
            task.filename = args.filename
        if kind == "torrent":
            pass                     # delegado ao aria2 externo pela fábrica
        elif args.ytdlp or (getattr(args, "section", "") or ""):
            # section precisa do yt-dlp (--download-sections)
            task.use_ytdlp_downloader = True
        else:
            # delegação automática: link de PÁGINA (YouTube, Instagram…)
            # e yt-dlp instalado -> usa o yt-dlp sem precisar pedir.
            auto_delegate(task)
        if kind in ("hls", "dash") and not task.use_ytdlp_downloader:
            # manifest direto: analisa em silêncio p/ pegar a qualidade
            # certa (rep_id no MPD) e o par de áudio (mux com ffmpeg).
            # Falhou? segue como estava — download igual ao de antes.
            from minidm.media import attach_mux_hints

            attach_mux_hints(
                task, url, referer=args.referer or "",
                user_agent=args.user_agent or cfg.user_agent,
                cookie=args.cookie or cfg.cookie,
                proxy=args.proxy or cfg.proxy)
        if not task.category:
            # sem categoria explícita: deduz pela extensão (estilo IDM)
            from minidm.categories import effective_category

            task.category = effective_category(task)
        store.add(task)
        created.append(task)
        prof = f"  [{task.profile}]" if task.profile else ""
        print(f"[{task.id}] {task.filename}  <- {url}{prof}"
              + (f"  (+{len(task.mirrors)} mirror(s))" if task.mirrors else ""))
    if args.start:
        return _run_inline(store, cfg, [t.id for t in created])
    print("Use `python -m minidm start --all` ou `python -m minidm daemon`.")
    return 0


def cmd_list(args) -> int:
    cfg = _cfg(args)
    store = TaskStore(cfg.data_dir)
    tasks = store.all()
    if not tasks:
        print("Fila vazia.")
        return 0
    for t in tasks:
        _print_task_line(t)
    return 0


def cmd_start(args) -> int:
    cfg = _cfg(args)
    store = TaskStore(cfg.data_dir)
    if args.all:
        ids = [t.id for t in store.all()
               if t.state in (TaskState.QUEUED, TaskState.PAUSED, TaskState.ERROR)]
    else:
        ids = args.ids
        if not ids:
            print("Informe o id ou use --all.", file=sys.stderr)
            return 2
    return _run_inline(store, cfg, ids)


def _run_inline(store: TaskStore, cfg: AppConfig, ids: list[str]) -> int:
    """Roda o scheduler aqui mesmo até a fila selecionada esvaziar."""
    from minidm.scheduler import Scheduler

    sched = Scheduler(store, cfg)
    sched.start()
    n = sched.submit(ids)
    if n == 0:
        print("Nada para iniciar.")
        sched.shutdown()
        return 0
    try:
        if sys.stdout.isatty():
            from minidm.dashboard import live_dashboard

            live_dashboard(sched, throttle_bps=cfg.throttle_bps)
        else:
            sched.wait_idle()
    except KeyboardInterrupt:
        print("\nparando — progresso salvo")
    finally:
        sched.shutdown()

    exit_code = 0
    for t in store.all():
        if t.id in ids:
            _print_task_line(t)
            if t.state == TaskState.ERROR:
                exit_code = 1
    return exit_code


def cmd_pause(args) -> int:
    cfg = _cfg(args)
    store = TaskStore(cfg.data_dir)
    ok = store.get(args.id) is not None
    if not ok:
        print("Tarefa não encontrada.", file=sys.stderr)
        return 2
    # pausa local: marca o estado; se houver daemon ativo ele para no próximo
    # checkpoint via /pause — aqui garantimos o caso "não está rodando"
    t = store.get(args.id)
    if t.state in (TaskState.QUEUED, TaskState.ERROR):
        t.state = TaskState.PAUSED
        store.save()
    _try_api_pause(args.id)
    _print_task_line(t)
    return 0


def _try_api_pause(task_id: str, port: int = 9742) -> bool:
    """Se houver daemon rodando, avisa via API."""
    try:
        import json
        import urllib.request

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/pause",
            data=json.dumps({"id": task_id}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=2).read()
        return True
    except Exception:
        return False


def cmd_remove(args) -> int:
    cfg = _cfg(args)
    store = TaskStore(cfg.data_dir)
    ok = store.remove(args.id, delete_files=args.delete)
    if not ok:
        print("Tarefa não encontrada.", file=sys.stderr)
        return 2
    print("Removida." + (" (arquivos apagados)" if args.delete else ""))
    return 0


def cmd_hash(args) -> int:
    from minidm.verify import sha256_file

    print(sha256_file(args.file))
    return 0


def cmd_verify(args) -> int:
    """Revalida um arquivo já baixado: hash, checksum do servidor, assinatura."""
    from minidm import verify as v

    cfg = _cfg(args)
    path = args.file
    url = args.url
    remote_sha = remote_md = None
    if url and cfg.remote_checksums:
        print(f"procurando checksums publicados ao lado de {url} …")
        remote_sha, remote_md = v.fetch_remote_checksums(url, cfg.user_agent)
    print(f"verificando {path} …")
    report = v.verify_file(path, expected_sha256=args.sha256,
                           remote_sha256=remote_sha, remote_md5=remote_md,
                           check_signature=cfg.verify_signatures)
    print(f"  sha256 local     : {report['sha256']}")
    _flag("sha256 esperado  ", report["expected_sha256_ok"])
    _flag("sha256 do servidor", report["remote_sha256_ok"])
    _flag("md5 do servidor  ", report["remote_md5_ok"])
    if report["signature_status"]:
        print(f"  assinatura       : {report['signature_status']}")
        if report["signature_signer"]:
            print(f"  assinante        : {report['signature_signer']}")
    bad = [report[k] for k in ("expected_sha256_ok", "remote_sha256_ok",
                               "remote_md5_ok") if report[k] is False]
    return 1 if bad else 0


def _flag(label: str, value) -> None:
    if value is True:
        print(f"  {label}: OK")
    elif value is False:
        print(f"  {label}: DIVERGE")
    else:
        print(f"  {label}: (sem referência)")


def cmd_watch(args) -> int:
    from minidm import clipboard

    cfg = _cfg(args)
    store = TaskStore(cfg.data_dir)
    print(f"Observando a área de transferência ({cfg.clipboard_interval:.0f}s). Ctrl+C encerra.")

    def on_url(url: str):
        task = Task(url=url, dest_dir=args.dir or cfg.data_dir,
                    filename=filename_from(url), state=TaskState.QUEUED)
        auto_delegate(task)     # link de página -> yt-dlp, se disponível
        store.add(task)
        print(f"[{task.id}] capturado: {url}")

    try:
        clipboard.watch(on_url, interval=cfg.clipboard_interval)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_serve(args) -> int:
    cfg = _cfg(args)
    from minidm.daemon import run_daemon

    return run_daemon(cfg, watch_clipboard=False, dashboard=args.dashboard)


def cmd_gui(args) -> int:
    # a GUI carrega a própria configuração ao construir o app
    try:
        from minidm import gui
    except ImportError as e:
        # build mínimo / distro sem python3-tk: instrução em vez de traceback
        print(f"interface gráfica indisponível: {e}", file=sys.stderr)
        print("instale o tkinter (Debian/Ubuntu: `sudo apt install "
              "python3-tk`; Windows/macOS: o instalador oficial do Python "
              "já traz) ou use a CLI: `minidm add <url>`.",
              file=sys.stderr)
        return 2

    print("Abrindo a interface gráfica…")
    return gui.main()


def cmd_media(args) -> int:
    """Analisa uma URL de vídeo e mostra as qualidades (HLS/DASH/direto)."""
    from minidm.media import analyze

    cfg = _cfg(args)
    print(f"analisando {args.url} …" +
          (" (via yt-dlp)" if getattr(args, "ytdlp", False) else ""))
    r = analyze(args.url, referer=args.referer or "",
                user_agent=args.user_agent or cfg.user_agent,
                cookie=args.cookie or cfg.cookie,
                proxy=args.proxy or cfg.proxy,
                use_ytdlp=bool(getattr(args, "ytdlp", False)))
    if not r.get("ok"):
        if r.get("drm"):
            # com explicação completa (Spotify: aponta o `minidm spotify`)
            # ou o resumo de sempre (HLS/DASH com Widevine…)
            print(r.get("error") or
                  f"DRM ({r['drm']}): conteúdo protegido — "
                  f"não é possível baixar.", file=sys.stderr)
        else:
            print(f"falha: {r.get('error')}", file=sys.stderr)
        return 1
    if r.get("page"):
        # é uma PÁGINA e não há yt-dlp: explica em vez de listar
        # qualidades "originais" de um HTML
        from minidm.remote import page_error

        msg = page_error(args.url)
        if msg:
            print(f"falha: {msg}", file=sys.stderr)
            return 1
    dur = r.get("duration")
    print(f"tipo: {r['kind']}" + (f"  duração: {dur:.1f}s" if dur else "")
          + ("  (criptografado)" if r.get("encrypted") else "")
          + ("  ** AO VIVO (sem #EXT-X-ENDLIST) **" if r.get("live") else ""))
    for i, q in enumerate(r["qualities"]):
        size = f"  ~{human(q['estimated_size'])}" if q.get("estimated_size") else ""
        bw = f"  {q['bandwidth']/1e6:.1f} Mbps" if q.get("bandwidth") else ""
        print(f"  [{i}] {q['label']}{bw}{size}"
              + ("  [ao vivo]" if q.get("live") else ""))
    if args.download is not None:
        idx = args.download
        if not (0 <= idx < len(r["qualities"])):
            print("índice inválido.", file=sys.stderr)
            return 2
        q = r["qualities"][idx]
        store = TaskStore(cfg.data_dir)
        task = Task(url=q["url"], dest_dir=args.dir or cfg.data_dir,
                    filename=args.filename or r.get("filename") or "video",
                    state=TaskState.QUEUED,
                    kind="hls" if "hls" in (r["kind"], q["kind"]) else
                         ("dash" if "dash" in (r["kind"], q["kind"]) else "file"),
                    referer=args.referer or "",
                    page_title=getattr(args, "page_title", "") or "",
                    quality_label=q.get("label", ""),
                    cookie=args.cookie or cfg.cookie,
                    user_agent=args.user_agent or cfg.user_agent)
        # qualidade já analisada aqui: aproveita a escolha direto —
        # representação do MPD (senão re-escolheria a maior banda) e o
        # par de áudio p/ mux na engine própria (senão vídeo mudo).
        rep = q.get("dash") or {}
        if rep.get("id") and "dash" in (r["kind"], q["kind"]):
            task.stream = {"rep_id": rep["id"], "media": "video"}
        if isinstance(q.get("audio"), dict):
            from minidm.deps import ffmpeg_available

            if ffmpeg_available():
                task.mux_audio = dict(q["audio"])
        if getattr(args, "profile", ""):
            pstore = ProfileStore(cfg.data_dir)
            apply_profile(task, pstore, args.profile,
                          filename_override=args.filename or "",
                          dir_override=args.dir or "")
        store.add(task)
        print(f"[{task.id}] {q['label']} na fila — use `start {task.id}`"
              + (f"  [perfil {task.profile}]" if task.profile else ""))
        if args.start:
            return _run_inline(store, cfg, [task.id])
    return 0


def cmd_spotify(args) -> int:
    """Spotify -> metadados públicos -> busca em fonte NÃO-DRM -> fila.

    Fluxo (spotdl-style, sem Web API e sem login):
      URL -> página embed/oEmbed (título, artistas, duração, trackList)
          -> `ytsearch<n>:"Artista - Título"` (yt-dlp.describe)
          -> melhor candidato por |Δ duração| (gate de DRM de novo)
          -> Task com perfil "Música" (bestaudio -> mp3) na categoria
             "Músicas", com `origin_url` apontando pro link do Spotify.
    """
    from minidm import spotify as sp

    cfg = _cfg(args)
    kind, sid = sp.is_spotify_url(args.url)
    if not kind:
        print("URL do Spotify inválida — cole um link como "
              "https://open.spotify.com/track/… (track, album ou playlist).",
              file=sys.stderr)
        return 2
    if kind in ("episode", "show"):
        print("podcast (episode/show) do Spotify fica fora do escopo por "
              "ora — use track, album ou playlist.", file=sys.stderr)
        return 2
    if kind == "artist":
        print("URL de artista: use uma playlist ou track do artista "
              "(a lista de top-tracks exige OAuth).", file=sys.stderr)
        return 2

    # categoria estilo IDM: define pasta (base+subpasta) e perfil
    category = getattr(args, "category", "") or ""
    dest_dir = args.dir or cfg.data_dir
    profile = args.profile or ""
    if category:
        from minidm.categories import (category_folder, ensure_folder,
                                       get_category)

        cat = get_category(category)
        if not cat:
            print(f"categoria desconhecida: {category} "
                  "(use: Vídeos, Músicas, Programas, Documentos, "
                  "Imagens, Comprimidos)", file=sys.stderr)
            return 2
        if not args.dir:
            dest_dir = ensure_folder(category_folder(cat, cfg))
        if not profile:
            profile = cat.profile
    if not profile:
        profile = "Música"

    print(f"metadados do Spotify ({kind}) …")
    try:
        meta = sp.metadata(kind, sid, args.url)
    except Exception as exc:
        print(f"falha: {exc}", file=sys.stderr)
        return 1

    all_tracks = meta["tracks"]
    tracks = [t for t in all_tracks if t.get("playable", True)]
    skipped = len(all_tracks) - len(tracks)
    if args.limit and args.limit > 0:
        tracks = tracks[:args.limit]
    if meta.get("truncated"):
        print(f"aviso: lista chegou no teto do embed (~{100} faixas) — "
              "só o que coube será processado")
    if skipped:
        motivos = sorted({t.get("reason") or "indisponível"
                          for t in all_tracks if not t.get("playable", True)})
        print(f"aviso: {skipped} faixa(s) não tocável(is) na sua região/"
              f"conta ({', '.join(motivos)}) — pulada(s)")
    if not tracks:
        print("nenhuma faixa tocável nessa URL.", file=sys.stderr)
        return 1
    print(f"{meta['title']} — {len(tracks)} faixa(s) -> busca em fonte "
          f"não-DRM (perfil {profile})")

    store = TaskStore(cfg.data_dir)
    pstore = ProfileStore(cfg.data_dir)
    created: list[Task] = []
    erros = 0
    total = len(tracks)
    for i, tr in enumerate(tracks, 1):
        prefix = f"[{i}/{total}]"
        try:
            r = sp.resolve(tr, tolerance=args.tolerance,
                           strict=args.strict, no_match=args.no_match,
                           referer=args.referer or "",
                           user_agent=args.user_agent or cfg.user_agent,
                           cookie=args.cookie or cfg.cookie,
                           cookies_from_browser=cfg.cookies_from_browser)
        except sp.ResolveError as exc:
            print(f"{prefix} {tr['title']}: {exc}", file=sys.stderr)
            erros += 1
            continue
        except RuntimeError as exc:        # yt-dlp ausente / fora do ar
            print(f"{prefix} falha: {exc}", file=sys.stderr)
            return 1
        fname = sp.filename_for(tr)
        delta = ("" if r["diff"] is None else f"  Δ{r['diff']:.0f}s")
        if r["mismatch"]:
            delta += f" (fora da tolerância de {args.tolerance:g}s)"
        if args.dry_run:
            print(f"{prefix} {r['query']}  ->  {r['url']}{delta}")
            continue
        task = Task(url=r["url"], dest_dir=dest_dir, filename=fname,
                    state=TaskState.QUEUED, kind="file",
                    origin_url=args.url, page_title=meta["title"],
                    category=category,
                    referer="", proxy=args.proxy or "",
                    cookie=args.cookie or "",
                    user_agent=args.user_agent or "",
                    cookies_from_browser=cfg.cookies_from_browser)
        # perfil "Música": bestaudio -> mp3 (embed de metadados/capa);
        # info com o TÍTULO do Spotify p/ o template de nome não cair
        # no nome genérico do YouTube (watch, id do vídeo…)
        apply_profile(task, pstore, profile, info={"title": fname})
        task.use_ytdlp_downloader = True   # perfil não delega sozinho
        task.origin_url = args.url
        store.add(task)
        created.append(task)
        print(f"{prefix} [{task.id}] {task.filename}  <- {r['url']}  "
              f"[{task.profile}]{delta}")
    if args.dry_run:
        if erros:
            return 1
        print("dry-run: nada foi enfileirado.")
        return 0
    if not created:
        return 1
    if args.start:
        return _run_inline(store, cfg, [t.id for t in created])
    print("Use `python -m minidm start --all` ou `python -m minidm daemon`.")
    return 1 if erros else 0


def cmd_deps(args) -> int:
    """Diagnóstico de dependências: o que falta e como instalar."""
    from minidm import deps

    st = deps.status()
    print("dependências do minidm\n")
    for name in ("ytdlp", "ffmpeg", "paramiko"):
        info = st[name]
        mark = "OK " if info["available"] else "FALTA"
        extra = ""
        if name == "ytdlp" and info.get("version"):
            extra = f"  v{info['version']}"
        print(f"  [{mark:5}] {name:7} {info['path'] or ''}{extra}")
        if not info["available"]:
            print(f"           instalar: {info['install']}")
    # (E) aviso de yt-dlp desatualizado (sites mudam; >90 dias costuma quebrar)
    if st["ytdlp"].get("outdated"):
        print(f"\n  ! yt-dlp v{st['ytdlp']['version']} tem mais de 90 dias — "
              "sites mudam,\nprefira atualizar:  python -m pip install -U yt-dlp")
    print("\nfuncionalidades:")
    for feat, ok in st["features"].items():
        print(f"  {'✓' if ok else '✗'} {feat}")
    if not st["ytdlp"]["available"]:
        print("\nsem o yt-dlp, só links diretos (mp4/m3u8/mpd/arquivos) "
              "funcionam.\ncom ele, qualquer site comum funciona colando o link.")
    if not st["ffmpeg"]["available"]:
        print("\nsem o ffmpeg, downloads continuam funcionando; só faltam "
              "conversões (mp3),\nembed de miniatura/metadados e mux "
              "vídeo+áudio.")
    if not st["paramiko"]["available"]:
        print("\nsem o paramiko, downloads FTP funcionam (ftplib é nativo); "
              "só falta o SFTP.")
    return 0


def cmd_ext(args) -> int:
    """Instala/detecta a extensão do navegador (Chrome/Edge) — híbrido."""
    from minidm import extsetup

    cfg = _cfg(args)
    act = args.action

    if act == "status":
        st = extsetup.status(cfg.data_dir, ext_dir=args.ext_dir or "")
        idtxt = st["ext_id"] or "(sem chave ainda — rode `minidm ext install|guided` para gerar)"
        print(f"extensão (id estável): {idtxt}")
        print(f"pasta: {st['ext_dir']}"
              + ("  [existe]" if os.path.isdir(st['ext_dir']) else "  [AUSENTE]"))
        print(f"CRX gerado: {'sim' if st['crx_present'] else 'não'}   "
              f"API local rodando: {'sim' if st['api_running'] else 'não'}")
        for b in st["browsers"]:
            if not b["present"]:
                continue
            print(f"\n{b['name']}  ({b['user_data_dir']})")
            any_p = False
            for p in b["profiles"]:
                if p["installed"]:
                    any_p = True
                    state = "habilitada" if p.get("state") == 1 else \
                            ("desabilitada" if p.get("state") == 0 else "carregada")
                    ver = f"v{p['version']}" if p.get("version") else ""
                    nm = p.get("ext_name") or "minidm bridge"
                    print(f"  [{p['name']}] INSTALADA — {nm} {ver}  {state}  "
                          f"(location={p.get('location')}: "
                          f"{p.get('location_label')})")
                    print(f"          path: {p.get('path')}")
            if not any_p:
                print("  (extensão do minidm não instalada)")
            pol = st["policy"].get(b["name"]) or {}
            mine = [v for v in pol.values()
                    if st["ext_id"] and st["ext_id"] in v]
            if mine:
                print(f"  política forcelist: {mine[0]}")
        return 0

    if act == "install":
        if not extsetup.default_ext_dir() and not args.ext_dir:
            print("pasta da extensão ausente.", file=sys.stderr)
            return 1
        rep = extsetup.install_policy(
            cfg.data_dir, ext_dir=args.ext_dir or "",
            browsers=tuple(args.browser or ("chrome", "edge")),
            api_port=cfg.api_port)
        print(f"CRX3 gerado (id {rep['ext_id']}) e política escrita:")
        for b, k in rep["policy_keys"].items():
            print(f"  {b}: {k}")
        if rep["api_running"]:
            print(f"\nAPI local ativa em 127.0.0.1:{cfg.api_port} — o "
                  "navegador vai baixar o CRX sozinho.")
        else:
            print(f"\nATENÇÃO: a API local (127.0.0.1:{cfg.api_port}) não "
                  "está rodando.\nO navegador só consegue instalar se ela "
                  "servir o CRX. Inicie com\n`minidm daemon` (ou `minidm "
                  "serve`) e reabra o navegador.\nSe não funcionar, use "
                  "`minidm ext guided` (modo manual garantido).")
        return 0

    if act == "guided":
        rep = extsetup.guided(cfg.data_dir, ext_dir=args.ext_dir or "")
        print(f"pasta da extensão: {rep['ext_dir']}")
        print("  caminho copiado p/ área de transferência: "
              + ("sim" if rep["copied_to_clipboard"] else "não"))
        print("  pasta aberta no Explorador: "
              + ("sim" if rep["explorer_opened"] else "não"))
        print("\npasso a passo:")
        for i, s in enumerate(rep["steps"], 1):
            print(f"  {i}. {s}")
        return 0

    if act == "uninstall":
        rep = extsetup.uninstall_policy(
            cfg.data_dir, browsers=tuple(args.browser or ("chrome", "edge")))
        print(f"política removida de: "
              f"{[b for b, ok in rep['removed'].items() if ok] or 'nenhum'}")
        print("(a extensão 'unpacked' já instalada, se houver, é removida "
              "pela própria página de extensões do navegador)")
        return 0

    print(f"ação desconhecida: {act}", file=sys.stderr)
    return 2


def cmd_profiles(args) -> int:
    """Lista/cria perfis e mostra os templates de comando."""
    cfg = _cfg(args)
    store = ProfileStore(cfg.data_dir)
    if args.new:
        from minidm.profiles import Profile
        if store.get_profile(args.new):
            print(f"perfil já existe: {args.new}", file=sys.stderr)
            return 1
        store.profiles.append(Profile(name=args.new))
        store.save()
        print(f"perfil criado: {args.new}  (edite {store.path})")
        return 0
    if args.show:
        p = store.get_profile(args.show)
        if not p:
            print(f"perfil não encontrado: {args.show}", file=sys.stderr)
            return 1
        print(f"perfil: {p.name}")
        for k, v in vars(p).items():
            print(f"  {k}: {v}")
        return 0
    print("perfis:")
    for p in store.profiles:
        extra = f"  (ytdlp={p.format_target})" if p.format_target else ""
        print(f"  {p.name:12} qualidade={p.quality:18} "
              f"nome={p.filename_template}{extra}")
    print("\ntemplates de comando:")
    for c in store.command_templates:
        flags = []
        if c.use_as_extra_command_audio: flags.append("áudio")
        if c.use_as_extra_command_video: flags.append("vídeo")
        if c.use_as_extra_command_data_fetching: flags.append("análise")
        rx = f"  url~{c.url_regex}" if c.url_regex else ""
        print(f"  {c.title:28} [{', '.join(flags) or '-'}]{rx}")
        if c.content:
            print(f"      args: {c.content}")
    return 0


def cmd_daemon(args) -> int:
    cfg = _cfg(args)
    from minidm.daemon import run_daemon
    return run_daemon(cfg, watch_clipboard=not args.no_clipboard,
                      dashboard=args.dashboard)


def cmd_config(args) -> int:
    cfg = _cfg(args)
    if args.action == "show":
        import json
        from dataclasses import asdict

        from minidm import portable

        d = asdict(cfg)
        d.pop("data_dir", None)
        # a pasta de dados não é editável por aqui (é o "onde moro"):
        # ela é onde ficam config.json + fila — portable flag muda ela.
        # A marca só aparece se ESTA config mora na pasta portable
        # (--data-dir explícito com flag presente não é portable).
        pd = portable.data_dir()
        modo = "   [portable: portable.flag]" if pd and cfg.data_dir == pd \
            else ""
        print(f"data_dir: {cfg.data_dir}{modo}")
        print(json.dumps(d, indent=2))
        return 0
    # set
    if not hasattr(cfg, args.key):
        print(f"chave desconhecida: {args.key}", file=sys.stderr)
        return 2
    current = getattr(cfg, args.key)
    value = args.value
    if isinstance(current, bool):
        value = value.lower() in ("1", "true", "yes", "on")
    elif isinstance(current, int):
        value = int(value)
    elif isinstance(current, float):
        value = float(value)
    setattr(cfg, args.key, value)
    cfg.save()
    print(f"{args.key} = {value!r}  (salvo em {cfg.config_path})")
    return 0


def cmd_autostart(args) -> int:
    """Liga/desliga/mostra o "iniciar com o sistema" (chave Run no
    Windows, desktop entry no Linux) — o minidm abre sozinho no login."""
    from minidm import autostart

    if not autostart.supported():
        print("autostart indisponível nesta plataforma — só Windows "
              "(chave Run do registro) e Linux (desktop entry XDG).",
              file=sys.stderr)
        return 1

    act = args.action
    if act == "status":
        st = autostart.status()
        print(f"autostart: {'ATIVO' if st['enabled'] else 'desligado'}"
              f"   ({st['backend']})")
        print(f"comando registrado: {st['registered'] or '(nenhum)'}")
        if st["stale"]:
            print(f"ATENÇÃO: registro aponta para outra instalação — "
                  f"rode `minidm autostart on` de novo para corrigir "
                  f"(atual: {st['command']})")
        return 0
    if act == "on":
        try:
            cmd = autostart.enable()
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"autostart ATIVO — o minidm abre no login com:\n  {cmd}")
        return 0
    if act == "off":
        if autostart.disable():
            print("autostart desligado.")
        else:
            print("autostart já estava desligado.")
        return 0
    print(f"ação desconhecida: {act}", file=sys.stderr)
    return 2


def cmd_shortcuts(args) -> int:
    """Atalhos no Menu Iniciar (Windows) / menu de aplicativos (Linux) —
    o zip é portátil e sem instalador; este comando cria os atalhos do
    usuário (GUI + LEIA-ME) sem admin."""
    from minidm import shortcuts

    if not shortcuts.supported():
        print("atalhos indisponíveis nesta plataforma — só Windows "
              "(Menu Iniciar) e Linux (menu de aplicativos).",
              file=sys.stderr)
        return 1

    act = args.action
    if act == "status":
        st = shortcuts.status()
        print(f"atalhos: {'ATIVOS' if st['enabled'] else 'desligados'}"
              f"   ({st['backend']})")
        for p in st["paths"]:
            falta = "  (falta — rode `minidm shortcuts on`)" \
                if p in st["missing"] else ""
            print(f"  {p}{falta}")
        if st["stale"]:
            print(f"ATENÇÃO: atalho aponta para outra instalação — "
                  f"rode `minidm shortcuts on` de novo para corrigir "
                  f"(atual: {st['command']})")
        return 0
    if act == "on":
        try:
            paths = shortcuts.enable()
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("atalhos criados:")
        for p in paths:
            print(f"  {p}")
        return 0
    if act == "off":
        if shortcuts.disable():
            print("atalhos removidos.")
        else:
            print("nenhum atalho para remover.")
        return 0
    print(f"ação desconhecida: {act}", file=sys.stderr)
    return 2


# --------------------------------------------------------------------- main
def _add_net_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--proxy", help="proxy http://host:port ou socks5://host:port")
    p.add_argument("--cookie", help="header Cookie completo")
    p.add_argument("--user-agent", dest="user_agent", help="User-Agent")
    p.add_argument("--referer", help="URL da página de origem (muitos CDNs exigem)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="minidm",
                                description="Gerenciador de downloads didático (v2).")
    p.add_argument("--version", action="version", version=f"minidm {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=None,
                        help="diretório de estado (padrão: ~/.minidm, "
                             "ou ./data na raiz com portable.flag)")
    common.add_argument("--throttle", type=int, default=None,
                        help="limite global de banda em bytes/segundo")
    common.add_argument("--retries", type=int, default=None,
                        help="tentativas por segmento")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="adiciona URL(s) à fila", parents=[common])
    a.add_argument("urls", nargs="+")
    a.add_argument("--dir", help="diretório de destino")
    a.add_argument("--segments", type=int, default=None,
                   help="nº de segmentos (0/omitido = automático)")
    a.add_argument("--mirror", action="append",
                   help="URL alternativa do mesmo arquivo (pode repetir)")
    a.add_argument("--sha256", help="hash esperado (valida ao concluir)")
    a.add_argument("--profile", help="perfil de download (ex.: Música, Vídeo)")
    a.add_argument("--category", metavar="CAT",
                   help="categoria estilo IDM (Vídeos, Músicas, Programas…) "
                        "— define a pasta e o perfil; Vídeos é a padrão")
    a.add_argument("--height", type=int, metavar="P",
                   help="teto de altura do vídeo (ex.: 720, 1080)")
    a.add_argument("--ext", metavar="CONT",
                   help="container de vídeo pedido (mp4, webm…)")
    a.add_argument("--filename", help="nome do arquivo final (sobrepõe o perfil)")
    a.add_argument("--ytdlp", action="store_true",
                   help="delegar o download ao yt-dlp (se instalado)")
    a.add_argument("--cookies-from-browser", dest="cookies_from_browser",
                   metavar="NAV",
                   help="usa a sessão do navegador do usuário (chrome, edge, "
                        "firefox…) via yt-dlp — p/ sites que exigem login")
    a.add_argument("--playlist", action="store_true",
                   help="expande URL de playlist em várias tarefas "
                        "(yt-dlp --flat-playlist)")
    a.add_argument("--section", metavar="INI-FIM",
                   help="baixa só este trecho (ex.: 00:01:00-00:02:00) "
                        "— delega ao yt-dlp --download-sections")
    a.add_argument("--sponsorblock", metavar="CATS",
                   help="remove trechos de patrocínio (all, ou sponsor,"
                        "selfpromo,…) — requer ffmpeg")
    _add_net_flags(a)
    a.add_argument("--start", action="store_true", help="começa já baixar")
    a.set_defaults(func=cmd_add)

    a = sub.add_parser("profiles", help="lista perfis e templates de comando",
                       parents=[common])
    a.add_argument("--new", metavar="NOME", help="cria um perfil novo")
    a.add_argument("--show", metavar="NOME", help="mostra um perfil")
    a.set_defaults(func=cmd_profiles)

    a = sub.add_parser("deps", help="mostra dependências externas "
                                    "(yt-dlp, ffmpeg) e como instalar",
                       parents=[common])
    a.set_defaults(func=cmd_deps)

    a = sub.add_parser("ext", help="gerencia a extensão do navegador "
                                   "(Chrome/Edge) — híbrido",
                       parents=[common])
    a.add_argument("action", choices=["status", "install", "guided",
                                      "uninstall"])
    a.add_argument("--ext-dir", dest="ext_dir",
                   help="pasta da extensão (padrão: browser_ext embarcada)")
    a.add_argument("--browser", action="append",
                   choices=["chrome", "edge"],
                   help="restringe aos navegadores citados (install/uninstall)")
    a.set_defaults(func=cmd_ext)

    a = sub.add_parser("list", help="lista a fila", parents=[common])
    a.set_defaults(func=cmd_list)

    a = sub.add_parser("start", help="processa a fila até terminar", parents=[common])
    a.add_argument("ids", nargs="*")
    a.add_argument("--all", action="store_true")
    a.set_defaults(func=cmd_start)

    a = sub.add_parser("pause", help="pausa uma tarefa", parents=[common])
    a.add_argument("id")
    a.set_defaults(func=cmd_pause)

    a = sub.add_parser("remove", help="remove tarefa da fila", parents=[common])
    a.add_argument("id")
    a.add_argument("--delete", action="store_true",
                   help="apaga também o .part/.meta parcial")
    a.set_defaults(func=cmd_remove)

    a = sub.add_parser("hash", help="SHA-256 de um arquivo", parents=[common])
    a.add_argument("file")
    a.set_defaults(func=cmd_hash)

    a = sub.add_parser("verify", help="revalida um arquivo baixado",
                       parents=[common])
    a.add_argument("file")
    a.add_argument("--url", help="URL original (busca .sha256/.md5 do servidor)")
    a.add_argument("--sha256", help="hash esperado")
    _add_net_flags(a)
    a.set_defaults(func=cmd_verify)

    a = sub.add_parser("watch", help="observa a área de transferência",
                       parents=[common])
    a.add_argument("--dir")
    a.set_defaults(func=cmd_watch)

    a = sub.add_parser("daemon", help="scheduler + clipboard + API local",
                       parents=[common])
    a.add_argument("--no-clipboard", action="store_true")
    a.add_argument("--dashboard", action="store_true",
                   help="mostra TUI no terminal")
    a.set_defaults(func=cmd_daemon)

    a = sub.add_parser("tui", help="daemon com dashboard ao vivo",
                       parents=[common])
    a.add_argument("--no-clipboard", action="store_true")
    a.set_defaults(func=lambda args: run_tui(args))

    a = sub.add_parser("serve", help="API local sem clipboard",
                       parents=[common])
    a.add_argument("--dashboard", action="store_true")
    a.set_defaults(func=cmd_serve)

    a = sub.add_parser("gui", help="interface gráfica (tkinter)",
                       parents=[common])
    a.set_defaults(func=cmd_gui)

    a = sub.add_parser("media", help="analisa vídeo (HLS/DASH) e lista qualidades",
                       parents=[common])
    a.add_argument("url", help="URL do .m3u8/.mpd ou do vídeo")
    a.add_argument("--download", type=int, metavar="ÍNDICE",
                   help="baixa a qualidade de índice N (listada acima)")
    a.add_argument("--filename", help="nome do arquivo final")
    a.add_argument("--dir", help="diretório de destino")
    a.add_argument("--profile", help="perfil de download (ex.: Música, Vídeo)")
    a.add_argument("--page-title", dest="page_title",
                   help="título da página (melhora o nome sugerido)")
    a.add_argument("--start", action="store_true",
                   help="começa já baixar (com --download)")
    a.add_argument("--ytdlp", action="store_true",
                   help="analisa com o yt-dlp instalado (sites complexos)")
    _add_net_flags(a)
    a.set_defaults(func=cmd_media)

    a = sub.add_parser("spotify",
                       help="música/playlist do Spotify -> fila (metadados "
                            "públicos + busca em fonte não-DRM)",
                       parents=[common])
    a.add_argument("url", help="link do Spotify (track, album ou playlist)")
    a.add_argument("--dir", help="diretório de destino")
    a.add_argument("--profile", help="perfil de download (padrão: Música)")
    a.add_argument("--category", metavar="CAT", default="Músicas",
                   help="categoria estilo IDM (padrão: Músicas = pasta "
                        "Músicas + perfil Música -> mp3)")
    a.add_argument("--start", action="store_true",
                   help="começa já a baixar as faixas resolvidas")
    a.add_argument("--limit", type=int, default=0, metavar="N",
                   help="máximo de faixas (0 = todas; o embed vai até ~100)")
    a.add_argument("--dry-run", action="store_true",
                   help="só mostra a busca e o vídeo escolhido, "
                        "sem enfileirar nada")
    a.add_argument("--tolerance", type=float, default=10.0, metavar="SEG",
                   help="diferença máxima de duração aceita vs. o Spotify "
                        "(padrão: 10 s)")
    a.add_argument("--strict", action="store_true",
                   help="falha se nenhum candidato casar na duração")
    a.add_argument("--no-match", action="store_true",
                   help="não compara duração: confia no 1º resultado")
    a.add_argument("--cookies-from-browser", dest="cookies_from_browser",
                   metavar="NAV",
                   help="usa a sessão do navegador do usuário (yt-dlp)")
    _add_net_flags(a)
    a.set_defaults(func=cmd_spotify)

    a = sub.add_parser("config", help="mostra/edita configuração",
                       parents=[common])
    a.add_argument("action", choices=["show", "set"])
    a.add_argument("key", nargs="?")
    a.add_argument("value", nargs="?")
    a.set_defaults(func=cmd_config)

    a = sub.add_parser("autostart",
                       help="iniciar com o sistema (registro no Windows, "
                            "desktop entry no Linux)")
    a.add_argument("action", choices=["on", "off", "status"])
    a.set_defaults(func=cmd_autostart)

    a = sub.add_parser("shortcuts",
                       help="atalhos no Menu Iniciar (Windows) / "
                            "aplicativos (Linux)")
    a.add_argument("action", choices=["on", "off", "status"])
    a.set_defaults(func=cmd_shortcuts)

    return p


def run_tui(args) -> int:
    cfg = _cfg(args)
    from minidm.daemon import run_daemon

    return run_daemon(cfg, watch_clipboard=not args.no_clipboard,
                      dashboard=True)


def _safe_stdio() -> None:
    """Console cp1252 (Windows sem UTF-8) não tem ✓/✗/— e derrubava o CLI.

    Reconfigura stdout/stderr p/ não explodir com UnicodeEncodeError;
    caracteres fora do conjunto viram `?` (saída legível, sem traceback).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")     # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass                    # stream sem reconfigure (teste, StringIO)


def _hide_console_if_own() -> None:
    """Esconde o console do .exe único quando ele é só nosso.

    No onefile (`console=True`) o duplo clique abre uma janela de
    console junto da GUI. Se o processo veio de um cmd/PowerShell, o
    console é compartilhado com o shell do usuário e NÃO pode sumir.
    `GetConsoleProcessList` distingue os casos: o duplo clique tem só
    o bootloader (pai) + o app (filho) = 2; cmd/PowerShell somam o
    shell = 3+ (medido em Windows 11 com PyInstaller 6). Só Windows +
    congelado; em dev/testes é no-op.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        procs = (ctypes.c_uint * 4)()
        if k32.GetConsoleProcessList(procs, 4) <= 2:
            hwnd = k32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)   # SW_HIDE
    except Exception:                  # noqa: BLE001 — cosmético
        pass


def main(argv: list[str] | None = None) -> int:
    _safe_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        # Duplo clique no executável sem argumentos: abre a GUI — o minidm
        # se comporta como programa (IDM), não como ferramenta de terminal
        # (antes o argparse exigia subcomando, a janela abria o erro e
        # fechava: dava a impressão de que "não abriu"). Ajuda em
        # `minidm --help`.
        _hide_console_if_own()
        return cmd_gui(None)
    args = build_parser().parse_args(argv)
    if args.cmd == "config" and args.action == "set" and not (args.key and args.value):
        print("uso: minidm config set <chave> <valor>", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
