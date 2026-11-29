from __future__ import annotations

import os
import random
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import privacy_patch as privacy

VERSION = "1.5"

# Fragmentos simultaneos DENTRO de una pista (solo aplica a fuentes HLS).
FRAGMENTS = 8
# Pistas descargadas EN PARALELO (reparto por playlist_items). SoundCloud puede
# limitar por tasa, por eso un valor conservador es mas fiable que uno alto.
MAX_WORKERS = 3
# Pasadas de recuperacion para reintentar solo las pistas que quedaron sin WAV.
RECOVERY_PASSES = 2
# Backoff exponencial para reintentos de red (segundos).
RETRY_BASE = 2.0
RETRY_CAP = 30.0
# Pausa entre peticiones: suave en modo normal, mas amplia al recuperar.
PER_REQUEST_SLEEP = 0.25
RECOVERY_REQUEST_SLEEP = 1.0
SOCKET_TIMEOUT = 25

_ORIG_CONVERT = None
_ORIG_RESET = None
_ORIG_SNAPSHOT = None
_ORIG_POST = None
_START = threading.Lock()
_ANSI_RE = re.compile(r"\x1B(?:\[[0-?]*[ -/]*[@-~]|[@-_])")


def _retry_sleep(n: int) -> float:
    """Backoff exponencial con jitter para reintentos de red/extractor."""
    try:
        attempt = max(0, int(n) - 1)
    except (TypeError, ValueError):
        attempt = 0
    delay = min(RETRY_BASE * (2 ** attempt), RETRY_CAP)
    return delay + random.uniform(0.0, min(1.0, delay * 0.25))


def wav_bits(p: Path) -> int | None:
    try:
        chunks = privacy._scan_riff_chunks(p)
        fmt = next((x for x in chunks if x[0] == b"fmt "), None)
        if not fmt or fmt[2] < 16:
            return None
        with p.open("rb") as h:
            h.seek(fmt[1] + 14)
            raw = h.read(2)
        return int.from_bytes(raw, "little") if len(raw) == 2 else None
    except Exception:
        return None


def clean_wav(p: Path, bits: int | None = None) -> bool:
    try:
        ok = [x[0] for x in privacy._scan_riff_chunks(p)] == [b"fmt ", b"data"]
        return ok and (bits is None or wav_bits(p) == bits)
    except Exception:
        return False


def final_path(info: dict[str, Any]) -> Path:
    folder = privacy._clean_component(
        info.get("playlist_title") or info.get("album") or info.get("uploader"),
        "Descargas",
        64,
    )
    title = privacy._clean_component(info.get("title"), "Pista", 112)
    idx = info.get("playlist_index") or info.get("track_number")
    prefix = ""
    try:
        if idx is not None and int(idx) > 0:
            prefix = f"{int(idx):03d} - "
    except (TypeError, ValueError):
        pass
    return privacy.app.DOWNLOAD_ROOT / folder / f"{prefix}{title}.wav"


def choose_path(info: dict[str, Any], overwrite: bool) -> Path:
    target = final_path(info)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Si llegamos a convertir, el filtro ya determinó que el archivo esperado
    # falta, está sucio, tiene otra profundidad o se forzó la descarga.
    return target


def purge_file_metadata(p: Path) -> None:
    if hasattr(os, "listxattr") and hasattr(os, "removexattr"):
        try:
            for x in os.listxattr(p):
                try:
                    os.removexattr(p, x)
                except OSError:
                    pass
        except OSError:
            pass
    if os.name == "nt":
        try:
            os.remove(str(p) + ":Zone.Identifier")
        except OSError:
            pass
    try:
        now = time.time()
        os.utime(p, (now, now))
    except OSError:
        pass


def convert(
    source: Path,
    info: dict[str, Any],
    bits: int,
    keep: bool = False,
    *,
    overwrite: bool = False,
) -> Path:
    if bits not in {16, 24}:
        raise ValueError("Profundidad WAV no valida")
    p = _ORIG_CONVERT(source, info, bits, keep, overwrite=overwrite)
    purge_file_metadata(p)
    if not clean_wav(p, bits):
        p.unlink(missing_ok=True)
        raise RuntimeError(
            "El WAV final no supero la verificacion fmt/data y profundidad"
        )
    return p


def rate(v: float) -> str:
    if not v or v <= 0:
        return "--"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if v < 1024 or unit == "GB/s":
            return f"{v:.1f} {unit}" if v < 100 else f"{v:.0f} {unit}"
        v /= 1024
    return "--"


def eta(v: float | None) -> str:
    if v is None or v < 0:
        return "--"
    n = int(round(v))
    h, r = divmod(n, 3600)
    m, s = divmod(r, 60)
    return f"{h} h {m:02d} min" if h else (
        f"{m} min {s:02d} s" if m else f"{s} s"
    )


def _plain_log(value: Any) -> str:
    text = _ANSI_RE.sub("", str(value or ""))
    text = text.replace("\r", "").strip()
    return text


class CleanLogger:
    """Logger sin ANSI y con mensajes de error comprensibles para la UI."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def debug(self, message: str) -> None:
        text = _plain_log(message)
        if not text or text.startswith("[debug]"):
            return
        self.app.STATE.log(text)

    def info(self, message: str) -> None:
        text = _plain_log(message)
        if text:
            self.app.STATE.log(text)

    def warning(self, message: str) -> None:
        text = _plain_log(message)
        if not text:
            return
        if "Original download format is only available for registered users" in text:
            self.app.STATE.log(
                "El formato Original requiere una sesion de SoundCloud; "
                "se usara la mejor fuente publica disponible."
            )
            return
        self.app.STATE.log(f"Aviso: {text}")

    def error(self, message: str) -> None:
        text = _plain_log(message)
        with self.app.STATE.lock:
            self.app.STATE.had_download_errors = True
            if self.app.STATE.status in {"starting", "downloading", "converting"}:
                self.app.STATE.status = "downloading"
                self.app.STATE.message = (
                    "Una pista fallo; Soundwav continuara con las siguientes..."
                )
        if "HTTP Error 403" in text or "403: Forbidden" in text:
            self.app.STATE.log(
                "SoundCloud rechazo temporalmente una fuente de esta pista "
                "(HTTP 403). Se reintentara y, si persiste, se omite y la "
                "playlist continua."
            )
        self.app.STATE.log(f"Error: {text}")


class SafePublishPostProcessor(privacy.CleanWavPostProcessor):
    """Publica el WAV limpio en la carpeta de musica y evita que el paso

    interno de movimiento de yt-dlp (MoveFiles) relocalice —y luego la limpieza
    de temporales borre— el archivo ya publicado.

    El convert_to_wav_clean base ya deja el WAV final en DOWNLOAD_ROOT y pone
    info['filepath'] apuntando ahi. El problema es que yt-dlp, con outtmpl en el
    temporal, mueve ese filepath de vuelta al temporal y al terminar el temporal
    se elimina. Aqui devolvemos a yt-dlp una ruta DENTRO del temporal (el propio
    archivo fuente), de modo que su movimiento/limpieza nunca toca el WAV de
    musica; los restos del temporal se borran igual al finalizar.
    """

    def run(self, info: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
        app = privacy.app
        src = app.safe_text(info.get("filepath") or info.get("_filename"))
        if not src:
            src = app.safe_text(self._downloader.prepare_filename(info))
        files_to_delete, out = super().run(info)
        # Si la conversion fallo, super().run ya habria lanzado. Aqui el WAV ya
        # esta publicado y verificado en DOWNLOAD_ROOT: ocultamos esa ruta a
        # yt-dlp para que no la mueva. No pedimos borrar el fuente (lo hara la
        # limpieza del temporal), asi su MoveFiles opera solo dentro del temp.
        if src:
            out["filepath"] = src
            out["_filename"] = src
        return [], out


def patch_state(app: Any) -> None:
    global _ORIG_RESET, _ORIG_SNAPSHOT
    _ORIG_RESET = app.JobState.reset
    _ORIG_SNAPSHOT = app.JobState.snapshot

    def _extras(self: Any) -> None:
        self.skipped = 0
        self.speed_text = "--"
        self.eta_text = "--"
        # Progreso por hilo de descarga (clave: id de hilo).
        self._shards = {}
        # Muestreo de tamaño de pista para estimar el ETA del total.
        self._bytes_sum = 0.0
        self._tracks_sampled = 0
        self._workers = 1

    def reset(self: Any) -> None:
        _ORIG_RESET(self)
        with self.lock:
            _extras(self)

    def snapshot(self: Any) -> dict[str, Any]:
        d = _ORIG_SNAPSHOT(self)
        with self.lock:
            active = sum(
                1
                for sh in getattr(self, "_shards", {}).values()
                if sh.get("total", 0) > 0
            )
            d.update(
                skipped=getattr(self, "skipped", 0),
                speed_text=getattr(self, "speed_text", "--"),
                eta_text=getattr(self, "eta_text", "--"),
                workers=getattr(self, "_workers", 1),
                active=active,
            )
        return d

    app.JobState.reset = reset
    app.JobState.snapshot = snapshot

    # Inicializa solo los campos añadidos por v1.4+. No llama reset() aquí:
    # hacerlo pondría el estado en "starting" antes de una descarga real.
    with app.STATE.lock:
        _extras(app.STATE)


def _recompute(state: Any) -> None:
    """Recalcula porcentaje, velocidad y ETA agregando todos los hilos.

    Debe llamarse con state.lock tomado.
    """
    shards = list(state._shards.values())
    agg_speed = sum(sh["ema"] for sh in shards if sh["ema"] > 0)

    active_frac = 0.0
    inflight_count = 0
    inflight_remaining = 0.0
    for sh in shards:
        tot = sh.get("total", 0)
        if tot > 0:
            inflight_count += 1
            frac = sh["b"] / tot
            active_frac += frac if frac < 1.0 else 1.0
            inflight_remaining += max(tot - sh["b"], 0)

    done = state.completed + getattr(state, "skipped", 0) + state.failed
    if isinstance(state.total, int) and state.total > 0:
        total = state.total
    else:
        total = max(done + inflight_count, 1)

    state.percent = max(0.0, min(100.0, 100.0 * (done + active_frac) / total))
    state.speed_text = rate(agg_speed)

    avg = (state._bytes_sum / state._tracks_sampled) if state._tracks_sampled else 0.0
    if agg_speed > 0 and (avg > 0 or inflight_remaining > 0):
        not_started = max(0.0, total - done - inflight_count)
        est_bytes = not_started * avg + inflight_remaining
        state.eta_text = eta(est_bytes / agg_speed)
    else:
        state.eta_text = "--"

    state.speed = state.speed_text
    state.eta = state.eta_text


def progress(state: Any, d: dict[str, Any]) -> None:
    b = int(d.get("downloaded_bytes") or 0)
    total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
    now = time.monotonic()
    try:
        s = float(d.get("speed") or 0)
    except Exception:
        s = 0.0

    tid = threading.get_ident()
    with state.lock:
        sh = state._shards.get(tid)
        if sh is None:
            sh = {"b": 0, "total": 0, "t": now, "ema": 0.0}
            state._shards[tid] = sh
        if s <= 0 and b >= sh["b"] and now > sh["t"]:
            s = (b - sh["b"]) / (now - sh["t"])
        if s > 0:
            sh["ema"] = s if sh["ema"] <= 0 else sh["ema"] * 0.72 + s * 0.28
        sh["b"] = b
        sh["t"] = now
        sh["total"] = total
        _recompute(state)


def _shard_finished(state: Any) -> None:
    """Cierra la pista en curso de este hilo y muestrea su tamaño para el ETA."""
    tid = threading.get_ident()
    with state.lock:
        sh = state._shards.get(tid)
        if sh and sh.get("total", 0) > 0:
            state._bytes_sum += sh["total"]
            state._tracks_sampled += 1
        state._shards[tid] = {"b": 0, "total": 0, "t": time.monotonic(), "ema": 0.0}
        _recompute(state)


def _infer_failed(state: Any) -> int:
    """Pistas que aun faltan por producir. No muta el estado: una pista que

    fallo y luego se recupero deja de contar como fallida.
    """
    with state.lock:
        total = state.total
        completed = state.completed
        skipped = getattr(state, "skipped", 0)
        if isinstance(total, int) and total >= 0:
            return max(0, total - completed - skipped)
        return state.failed


def _probe_total(app: Any, url: str) -> int | None:
    """Cuenta las pistas sin descargarlas, para repartir el paralelismo y el ETA."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
        "socket_timeout": SOCKET_TIMEOUT,
        "cachedir": False,
    }
    try:
        with app.yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    entries = info.get("entries")
    if entries is None:
        return 1
    n = info.get("playlist_count")
    if isinstance(n, int) and n > 0:
        return n
    try:
        return sum(1 for _ in entries) or None
    except Exception:
        return None


def run(
    url: str,
    bits: int,
    _keep: bool,
    force: bool,
    state_prepared: bool = False,
) -> None:
    app = privacy.app
    if not state_prepared:
        app.STATE.reset()

    try:
        if bits not in {16, 24}:
            raise ValueError("Profundidad WAV no valida")

        app.DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)
        privacy.SESSION_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        skipped: set[str] = set()
        # En las pasadas de recuperacion no contamos como "ya existente" lo que
        # esta app acaba de descargar; solo lo verdaderamente preexistente del
        # paso principal debe sumar a "ya existentes".
        recovering = [False]

        def mf(info: dict[str, Any], *, incomplete: bool) -> str | None:
            n = info.get("playlist_count") or info.get("n_entries")
            if isinstance(n, int):
                with app.STATE.lock:
                    if not (isinstance(app.STATE.total, int) and app.STATE.total >= n):
                        app.STATE.total = n

            if force or incomplete:
                return None

            p = final_path(info)
            if not (p.exists() and clean_wav(p, bits)):
                return None

            if recovering[0]:
                return "El WAV limpio ya existe"

            key = str(info.get("id") or p)
            with app.STATE.lock:
                if key not in skipped:
                    skipped.add(key)
                    app.STATE.skipped += 1
                    new_skip = True
                else:
                    new_skip = False
            if new_skip:
                app.STATE.log(f"Ya existe WAV limpio; se omite: {p.name}")
            return "El WAV limpio ya existe"

        def hook(d: dict[str, Any]) -> None:
            if app.STATE.cancel_requested:
                raise app.yt_dlp.utils.DownloadCancelled("Cancelado por el usuario")

            info = d.get("info_dict") or {}
            title = app.safe_text(info.get("title"), "Procesando pista")
            n = info.get("playlist_count") or info.get("n_entries")
            if isinstance(n, int):
                with app.STATE.lock:
                    if not (isinstance(app.STATE.total, int) and app.STATE.total >= n):
                        app.STATE.total = n

            status = d.get("status")
            if status == "downloading":
                progress(app.STATE, d)
                with app.STATE.lock:
                    app.STATE.status = "downloading"
                    workers = getattr(app.STATE, "_workers", 1)
                    app.STATE.message = (
                        f"Descargando {workers} pistas en paralelo..."
                        if workers > 1
                        else "Descargando la mejor fuente disponible..."
                    )
                    app.STATE.current_title = title
            elif status == "finished":
                parts = [
                    str(x)
                    for x in (
                        info.get("format_note"),
                        info.get("acodec"),
                        info.get("ext"),
                    )
                    if x
                ]
                if info.get("abr"):
                    parts.append(f"{info['abr']} kb/s")
                if info.get("asr"):
                    parts.append(f"{info['asr']} Hz")
                if parts:
                    app.STATE.log("Fuente seleccionada: " + " | ".join(parts))
                _shard_finished(app.STATE)
                with app.STATE.lock:
                    app.STATE.status = "converting"
                    app.STATE.message = "Creando WAV limpio..."
                    app.STATE.current_title = title

        def build_opts(playlist_items: str | None, workers: int, gentle: bool) -> dict[str, Any]:
            frags = FRAGMENTS if workers <= 1 else max(1, FRAGMENTS // workers)
            opts: dict[str, Any] = {
                # Preferimos una fuente HTTP progresiva (mas estable, evita
                # algunos 403 de variantes HLS), pero caemos a cualquier audio
                # disponible (SoundCloud sirve muchas pistas solo por HLS) y
                # finalmente a "best". Nunca restringimos los formatos del
                # extractor: hacerlo dejaba pistas sin ningun formato.
                "format": "bestaudio[protocol^=http]/bestaudio/best",
                "outtmpl": str(
                    privacy.SESSION_TEMP_ROOT / "%(playlist_index|0)03d-%(id)s.%(ext)s"
                ),
                "yesplaylist": True,
                "noplaylist": False,
                "ignoreerrors": True,
                "continuedl": True,
                # En la recuperacion nunca forzamos: el filtro deja pasar solo lo
                # que aun no tiene WAV limpio, asi reintenta unicamente lo fallido.
                "overwrites": bool(force) and not gentle,
                "windowsfilenames": True,
                "trim_file_name": 120,
                "retries": 10,
                "fragment_retries": 10,
                "extractor_retries": 4,
                "file_access_retries": 5,
                "retry_sleep_functions": {
                    "http": _retry_sleep,
                    "fragment": _retry_sleep,
                    "extractor": _retry_sleep,
                    "file_access": _retry_sleep,
                },
                "socket_timeout": SOCKET_TIMEOUT,
                "concurrent_fragment_downloads": frags,
                "sleep_interval_requests": (
                    RECOVERY_REQUEST_SLEEP if gentle else PER_REQUEST_SLEEP
                ),
                "progress_hooks": [hook],
                "match_filter": mf,
                "logger": CleanLogger(app),
                "quiet": False,
                "no_warnings": False,
                "noprogress": True,
                "writethumbnail": False,
                "writeinfojson": False,
                "writedescription": False,
                "writesubtitles": False,
                "writeautomaticsub": False,
                "xattrs": False,
                "updatetime": False,
                "cachedir": False,
                "postprocessors": [],
            }
            if playlist_items:
                opts["playlist_items"] = playlist_items
            return opts

        def download_once(playlist_items: str | None, workers: int, gentle: bool) -> Any:
            opts = build_opts(playlist_items, workers, gentle)
            with app.yt_dlp.YoutubeDL(opts) as ydl:
                ydl.add_post_processor(
                    SafePublishPostProcessor(ydl, bits, overwrite=opts["overwrites"]),
                    when="post_process",
                )
                return ydl.download([url])

        app.STATE.log(
            f"WAV PCM {bits} bits; hasta {FRAGMENTS} fragmentos simultaneos por "
            "pista cuando el protocolo lo permite"
        )
        app.STATE.log(
            "SoundCloud: se prefiere una fuente HTTP progresiva estable y se "
            "cae a HLS u otra disponible si es lo unico que ofrece la pista."
        )
        app.STATE.log(
            "Chequeo por archivo real: solo se omite si el WAV esperado existe, "
            "esta limpio y coincide en profundidad"
        )

        # --- Conteo previo para repartir el paralelismo ---
        total = _probe_total(app, url)
        if isinstance(total, int) and total > 0:
            with app.STATE.lock:
                app.STATE.total = total
            app.STATE.log(f"Pistas detectadas: {total}")

        workers = 1
        if isinstance(total, int) and total > 1:
            workers = min(MAX_WORKERS, total)
        with app.STATE.lock:
            app.STATE._workers = workers

        # --- Descarga principal ---
        if workers > 1 and isinstance(total, int):
            app.STATE.log(
                f"Descargando hasta {workers} pistas en paralelo "
                f"({max(1, FRAGMENTS // workers)} fragmentos por pista)"
            )
            shards = [
                ",".join(str(k) for k in range(i + 1, total + 1, workers))
                for i in range(workers)
            ]
            shards = [s for s in shards if s]
            threads: list[threading.Thread] = []

            def worker(items: str) -> None:
                try:
                    download_once(items, workers, gentle=False)
                except app.yt_dlp.utils.DownloadCancelled:
                    pass
                except Exception as exc:  # noqa: BLE001 - se refleja en el log/UI
                    with app.STATE.lock:
                        app.STATE.had_download_errors = True
                    app.STATE.log(f"Error en un hilo de descarga: {_plain_log(exc)}")

            for items in shards:
                t = threading.Thread(
                    target=worker, args=(items,), daemon=True, name="soundwav-shard"
                )
                t.start()
                threads.append(t)
            for t in threads:
                t.join()
            result: Any = 0
        else:
            result = download_once(None, 1, gentle=False)

        # --- Pasadas de recuperacion: reintentan solo lo que falta ---
        recovering[0] = True
        passes = 0
        while not app.STATE.cancel_requested and passes < RECOVERY_PASSES:
            failed = _infer_failed(app.STATE)
            if failed <= 0:
                break
            passes += 1
            before = app.STATE.completed
            app.STATE.log(
                f"Reintentando {failed} pista(s) sin WAV (pasada {passes} de "
                f"{RECOVERY_PASSES})..."
            )
            with app.STATE.lock:
                app.STATE._workers = 1
                app.STATE.message = f"Reintentando {failed} pista(s) fallida(s)..."
            try:
                download_once(None, 1, gentle=True)
            except app.yt_dlp.utils.DownloadCancelled:
                break
            except Exception as exc:  # noqa: BLE001
                app.STATE.log(f"Error en el reintento: {_plain_log(exc)}")
                break
            if app.STATE.completed <= before:
                # Sin progreso: las pistas restantes no son recuperables ahora.
                break

        failed = _infer_failed(app.STATE)
        with app.STATE.lock:
            # Reconcilia el contador con lo realmente ausente al terminar, para
            # que la UI (que lee state.failed) coincida con el mensaje final.
            app.STATE.failed = failed
            app.STATE.current_title = ""
            app.STATE.eta_text = "0 s"
            app.STATE.eta = "0 s"

            if app.STATE.cancel_requested:
                app.STATE.status = "cancelled"
                app.STATE.message = "Descarga cancelada"
            elif (
                result not in (0, None) or app.STATE.had_download_errors
            ) and app.STATE.completed == 0 and not app.STATE.skipped:
                app.STATE.status = "error"
                app.STATE.message = (
                    "No se pudo completar ninguna pista"
                    + (f"; {failed} fallaron" if failed else "")
                )
            else:
                app.STATE.status = "completed"
                app.STATE.percent = 100.0
                if failed:
                    app.STATE.message = (
                        f"Finalizado con errores: {app.STATE.completed} nuevas | "
                        f"{app.STATE.skipped} ya existentes | {failed} fallidas"
                    )
                elif app.STATE.completed or app.STATE.skipped:
                    app.STATE.message = (
                        f"Finalizado: {app.STATE.completed} nuevas | "
                        f"{app.STATE.skipped} ya existentes"
                    )
                else:
                    app.STATE.message = "No habia pistas nuevas para descargar"

        app.STATE.log(app.STATE.message)

    except app.yt_dlp.utils.DownloadCancelled:
        with app.STATE.lock:
            app.STATE.status = "cancelled"
            app.STATE.message = "Descarga cancelada"
            app.STATE.current_title = ""
    except Exception as e:
        with app.STATE.lock:
            app.STATE.status = (
                "cancelled" if app.STATE.cancel_requested else "error"
            )
            app.STATE.message = app.safe_text(e, "Error inesperado")
            app.STATE.current_title = ""
        app.STATE.log(f"Error: {_plain_log(e)}")
    finally:
        with app.STATE.lock:
            app.STATE.finished_at = time.time()
            app.STATE.ffmpeg_process = None
        shutil.rmtree(privacy.SESSION_TEMP_ROOT, ignore_errors=True)


def patch_html(app: Any) -> None:
    h = app.HTML
    h = h.replace(
        ".stats{display:flex;gap:16px;flex-wrap:wrap;color:var(--muted);font-size:14px}",
        ".stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));"
        "gap:10px;color:var(--muted);font-size:13px}.stats span{background:#0d0d15;"
        "border:1px solid #ffffff10;border-radius:11px;padding:10px}"
        "@media(max-width:720px){.stats{grid-template-columns:1fr 1fr}}",
    )
    h = h.replace(
        '<div class="stats"><span id="percent">0%</span><span id="count">0 pistas</span>'
        '<span id="speed"></span><span id="eta"></span></div>',
        '<div class="stats"><span id="percent">Progreso: 0%</span>'
        '<span id="count">Pistas: 0</span><span id="speed">Velocidad: --</span>'
        '<span id="eta">Restante: --</span></div>',
    )
    h = h.replace(
        "$('percent').textContent=`${Math.round(s.percent)}%`;",
        "$('percent').textContent=`Progreso: ${Math.round(s.percent)}%`;",
    )
    h = h.replace(
        "const base=s.total?`${s.completed}/${s.total} pistas`:`${s.completed} pistas`;"
        "$('count').textContent=s.failed?`${base} · ${s.failed} error(es)`:base;",
        "const done=s.completed+(s.skipped||0)+(s.failed||0);"
        "const base=s.total?`${done}/${s.total}`:`${done}`;"
        "const news=` | ${s.completed} nuevas`;"
        "const skip=s.skipped?` | ${s.skipped} existentes`:'';"
        "const errors=s.failed?` | ${s.failed} fallidas`:'';"
        "$('count').textContent=`Pistas: ${base}${news}${skip}${errors}`;",
    )
    h = h.replace(
        "$('speed').textContent=s.speed?`Velocidad: ${s.speed}`:'';"
        "$('eta').textContent=s.eta?`Faltan: ${s.eta}`:'';",
        "$('speed').textContent=`Velocidad: ${s.speed_text||'--'}`;"
        "$('eta').textContent=`Restante: ${s.eta_text||'--'}`;",
    )
    app.HTML = h


def apply(app: Any) -> None:
    global _ORIG_CONVERT, _ORIG_POST
    app.APP_VERSION = VERSION
    patch_state(app)
    _ORIG_CONVERT = privacy.convert_to_wav_clean

    privacy._final_destination = choose_path
    privacy.convert_to_wav_clean = convert
    privacy.run_download_clean = run
    app.convert_to_wav = convert
    app.run_download = run

    _ORIG_POST = app.RequestHandler.do_POST

    def post(self: Any) -> None:
        if urlparse(self.path).path != "/api/start":
            return _ORIG_POST(self)

        try:
            d = self.read_json()
            if not isinstance(d, dict):
                return self.send_json(
                    {"error": "El cuerpo JSON debe ser un objeto"},
                    app.HTTPStatus.BAD_REQUEST,
                )

            url = app.safe_text(d.get("url"))
            raw_bits = d.get("bit_depth", 24)
            raw_force = d.get("force_redownload", False)

            if isinstance(raw_bits, bool):
                return self.send_json(
                    {"error": "Profundidad WAV no valida"},
                    app.HTTPStatus.BAD_REQUEST,
                )
            try:
                bits = int(raw_bits)
            except (TypeError, ValueError):
                return self.send_json(
                    {"error": "Profundidad WAV no valida"},
                    app.HTTPStatus.BAD_REQUEST,
                )

            if not isinstance(raw_force, bool):
                return self.send_json(
                    {"error": "force_redownload debe ser booleano"},
                    app.HTTPStatus.BAD_REQUEST,
                )
            force = raw_force

            if not app.soundcloud_url_is_allowed(url):
                return self.send_json(
                    {"error": "URL de SoundCloud no valida"},
                    app.HTTPStatus.BAD_REQUEST,
                )
            if bits not in {16, 24}:
                return self.send_json(
                    {"error": "Profundidad WAV no valida"},
                    app.HTTPStatus.BAD_REQUEST,
                )

            with _START:
                if app.STATE.snapshot()["running"]:
                    return self.send_json(
                        {"error": "Ya hay una descarga en curso"},
                        app.HTTPStatus.CONFLICT,
                    )
                app.STATE.reset()
                threading.Thread(
                    target=run,
                    args=(url, bits, False, force, True),
                    daemon=True,
                    name="soundwav-download",
                ).start()

            self.send_json({"ok": True}, app.HTTPStatus.ACCEPTED)

        except Exception as e:
            self.send_json(
                {"error": f"Solicitud invalida: {_plain_log(e)}"},
                app.HTTPStatus.BAD_REQUEST,
            )

    app.RequestHandler.do_POST = post
    patch_html(app)
