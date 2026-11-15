"""Worker — process queue with daily cap, backfill-first."""

from __future__ import annotations

import json
import sys
import time
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any

from helios.audit import AuditLog
from helios.backfill import _series_dir, _load_meta
from helios.calliope import Calliope
from helios.config import HeliosConfig, file_roots, load_config
from helios.director import Director
from helios.ingest import ingest_external_queue
from helios.notify import Notifier
from helios.queue import Job, QueueStore
from helios.renderer import render_script, render_template
from helios.security import validate_job_id
from helios.youtube.auth import get_youtube
from helios.youtube.stats import YoutubeStatsCache
from helios.youtube.upload import upload_job, publish_video


class DailyLimitReached(Exception):
    pass


def _video_luma_qc(video_path: Path, *, samples: int = 3) -> dict[str, Any]:
    """Reject near-black renders (e.g. missing TTF → invisible card text)."""
    import json
    import subprocess

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,duration",
            "-of", "json", str(video_path),
        ],
        check=True, capture_output=True, text=True,
    )
    meta = json.loads(probe.stdout)
    stream = (meta.get("streams") or [{}])[0]
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    duration = float(stream.get("duration") or 0) or 1.0
    is_shorts = height > width

    dark_fracs: list[float] = []
    light_fracs: list[float] = []
    means: list[float] = []
    for i in range(samples):
        t = max(0.2, duration * (i + 1) / (samples + 1))
        frame = video_path.with_name(f".qc_{video_path.stem}_{i}.png")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(video_path), "-frames:v", "1", str(frame)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            from PIL import Image

            im = Image.open(frame).convert("RGB")
            # Downsample for speed
            im = im.resize((160, max(1, int(160 * im.height / im.width))))
            px = list(im.get_flattened_data()) if hasattr(im, "get_flattened_data") else list(im.getdata())
            n = len(px) or 1
            dark = sum(1 for r, g, b in px if (r + g + b) < 40) / n
            light = sum(1 for r, g, b in px if (r + g + b) > 400) / n
            mean = sum(r + g + b for r, g, b in px) / (3 * n)
            dark_fracs.append(dark)
            light_fracs.append(light)
            means.append(mean)
        finally:
            if frame.exists():
                frame.unlink(missing_ok=True)

    avg_dark = sum(dark_fracs) / max(1, len(dark_fracs))
    avg_light = sum(light_fracs) / max(1, len(light_fracs))
    avg_mean = sum(means) / max(1, len(means))
    # Brand cards are intentionally near-black; after yuv420p encode dark_frac is high.
    # Fail only when there is essentially no light text/caption signal.
    # 0.0015 leaves margin for shorts (1080x1920) where light text is a thin caption band.
    ok = avg_light >= 0.0015
    reason = ""
    if not ok:
        reason = (
            f"black_frame_qc: light_frac={avg_light:.4f} dark_frac={avg_dark:.2f} "
            f"mean_luma={avg_mean:.1f} ({width}x{height}) — refusing upload"
        )
    return {
        "ok": ok,
        "reason": reason,
        "dark_frac": round(avg_dark, 3),
        "light_frac": round(avg_light, 4),
        "mean_luma": round(avg_mean, 1),
        "width": width,
        "height": height,
        "is_shorts": is_shorts,
    }


def _channel_dict(cfg: HeliosConfig) -> dict[str, Any]:
    return {
        "handle": cfg.channel_handle,
        "default_category": cfg.default_category,
        "default_language": cfg.default_language,
    }


def _playlists_meta(cfg: HeliosConfig) -> dict[str, Any] | None:
    try:
        series = _series_dir(cfg)
        return _load_meta(series, 1).get("playlists")
    except FileNotFoundError:
        return None


UPLOAD_PRIVACY = "private"


def process_job(cfg: HeliosConfig, store: QueueStore, job: Job, audit: AuditLog, director: Director) -> None:
    render_dir = cfg.data_dir / "renders" / job.id
    # Every upload is private; a video becomes public only through _publish_job (`helios approve`
    # or HELIOS_AUTO_APPROVE). The job's own `youtube.privacy` used to decide it, and an external
    # queue producer could set it, so a queued job went public without approval (Vulnetix
    # GCVE-110-PYPI-2026-021897, CWE-863).
    privacy = UPLOAD_PRIVACY

    # Director metadata review
    review = director.review_metadata(job)
    if not review.get("approve", True):
        job.status = "skipped"
        job.error = review.get("reason", "director rejected")
        store.update_job(job)
        audit.append("job.skipped", job_id=job.id, data=review)
        return

    # Render phase
    if job.render_path:
        video_path = Path(job.render_path)
        srt_path = Path(job.srt_path) if job.srt_path else None
    elif job.script_path:
        job.status = "rendering"
        store.update_job(job)
        audit.append("render.start", job_id=job.id, data={"script": job.script_path})
        if cfg.dry_run:
            audit.append("render.dry_run", job_id=job.id)
            job.status = "awaiting_approval"
            store.update_job(job)
            return
        paths = render_script(cfg, Path(job.script_path), job.vars, render_dir)
        video_path = paths["video"]
        srt_path = paths.get("srt")
        audit.append("render.done", job_id=job.id, data={"file": str(video_path), "source": "calliope"})
    else:
        job.status = "rendering"
        store.update_job(job)
        audit.append("render.start", job_id=job.id)
        template_path = cfg.templates_dir / f"{job.template}.yaml"
        if not template_path.exists():
            raise FileNotFoundError(f"template not found: {template_path}")
        if cfg.dry_run:
            audit.append("render.dry_run", job_id=job.id)
            job.status = "awaiting_approval"
            store.update_job(job)
            return
        paths = render_template(cfg, template_path, job.vars, render_dir)
        video_path = paths["video"]
        srt_path = paths.get("srt")
        audit.append("render.done", job_id=job.id, data={"file": str(video_path)})

    if cfg.dry_run:
        job.status = "awaiting_approval"
        store.update_job(job)
        return

    qc = _video_luma_qc(video_path)
    if not qc["ok"]:
        job.status = "failed"
        job.error = qc["reason"]
        store.update_job(job)
        audit.append("render.qc_fail", job_id=job.id, data=qc)
        raise RuntimeError(qc["reason"])

    if not store.can_upload_today(cfg.max_uploads_per_day):
        job.status = "pending"
        store.update_job(job)
        raise DailyLimitReached()

    # Upload phase
    job.status = "uploading"
    store.update_job(job)
    if not cfg.youtube_client_secret or not cfg.youtube_token:
        raise FileNotFoundError("YOUTUBE_CLIENT_SECRET and YOUTUBE_TOKEN required")

    # YouTube Shorts shelf needs #Shorts in title for vertical renders.
    title = str(job.youtube.get("title") or "")
    if qc.get("is_shorts") and "#Shorts" not in title and "#shorts" not in title:
        job.youtube["title"] = (title[:90].rstrip() + " #Shorts")[:100]
        store.update_job(job)

    youtube = get_youtube(client_secret=cfg.youtube_client_secret, token_path=cfg.youtube_token)
    state = store.load_upload_state()
    episode_key = job.vars.get("episode", job.id)

    vid = upload_job(
        youtube,
        video_path=video_path,
        srt_path=srt_path,
        youtube_meta=job.youtube,
        channel=_channel_dict(cfg),
        state=state,
        playlists_meta=_playlists_meta(cfg),
        privacy=privacy,
        episode_key=episode_key,
    )
    store.save_upload_state(state)
    store.increment_daily_upload()

    job.video_id = vid
    job.error = None
    store.update_job(job)
    audit.append("youtube.uploaded", job_id=job.id, data={"video_id": vid, "privacy": privacy})

    if cfg.auto_approve:
        _publish_job(cfg, store, job, audit, actor="auto")
    else:
        job.status = "awaiting_approval"
        store.update_job(job)


def _publish_job(
    cfg: HeliosConfig,
    store: QueueStore,
    job: Job,
    audit: AuditLog,
    *,
    actor: str,
) -> None:
    with store.publication_lock(job.id):
        # The worker may have read its backlog before an operator hid this video.
        current = store.get_job(job.id)
        if current is None:
            raise ValueError(f"job not found: {job.id}")
        job.__dict__.update(current.__dict__)
        if actor == "auto" and job.status not in ("uploading", "awaiting_approval"):
            return
        _publish_locked(cfg, store, job, audit, actor=actor)


def _publish_locked(
    cfg: HeliosConfig, store: QueueStore, job: Job, audit: AuditLog, *, actor: str,
) -> None:
    if not job.video_id:
        raise ValueError("job has no video_id — not uploaded yet")
    if cfg.dry_run:
        job.status = "published"
        job.youtube["privacy"] = "public"
        store.update_job(job)
        audit.append("youtube.approved", job_id=job.id, actor=actor, data={"video_id": job.video_id, "dry_run": True})
        return

    youtube = get_youtube(client_secret=cfg.youtube_client_secret, token_path=cfg.youtube_token)
    publish_video(youtube, job.video_id, "public")
    job.status = "published"
    job.youtube["privacy"] = "public"
    store.update_job(job)
    state = store.load_upload_state()
    ep = job.vars.get("episode", job.id)
    if ep in state.get("videos", {}):
        state["videos"][ep]["privacy"] = "public"
        store.save_upload_state(state)
    audit.append("youtube.approved", job_id=job.id, actor=actor, data={"video_id": job.video_id})


def _recover_unpublished_jobs(store: QueueStore, audit: AuditLog) -> bool:
    """Recover old withdrawal states; refuse automatic publication on uncertain history."""
    waiting = store.list_jobs(status="awaiting_approval")
    if not waiting:
        return True
    last_action: dict[str, str] = {}
    complete = True
    try:
        with audit.path.open(encoding="utf-8") as events:
            for line in events:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict) or not isinstance(event.get("kind"), str):
                        raise ValueError("invalid audit event")
                    if event["kind"] in ("youtube.unpublished", "youtube.approved"):
                        if not isinstance(event.get("job_id"), str):
                            raise ValueError("publication event without job id")
                        last_action[validate_job_id(event["job_id"])] = event["kind"]
                except (ValueError, TypeError):
                    # Keep scanning to recover known withdrawals, but do not trust the
                    # remaining backlog for automatic approval if any event is uncertain.
                    complete = False
    except (OSError, UnicodeError):
        complete = False
    for previous in waiting:
        if last_action.get(previous.id) != "youtube.unpublished":
            continue
        with store.publication_lock(previous.id):
            job = store.get_job(previous.id)
            if job is None or job.status != "awaiting_approval":
                continue
            job.status = "unpublished"
            job.youtube["privacy"] = "private"
            store.update_job(job)
            state = store.load_upload_state()
            ep = job.vars.get("episode", job.id)
            if ep in state.get("videos", {}):
                state["videos"][ep]["privacy"] = "private"
                store.save_upload_state(state)
    return complete


# YouTube's per-channel upload cap counts a rolling day; a refused upload waits this long before
# the worker renders and tries again.
UPLOAD_LIMIT_PAUSE_SEC = 6 * 3600

def run_worker(cfg: HeliosConfig | None = None, *, max_jobs: int | None = None) -> int:
    cfg = cfg or load_config()
    store = QueueStore(cfg.data_dir, file_roots=file_roots(cfg))
    audit = AuditLog(cfg.data_dir / "audit.jsonl")
    notifier = Notifier(cfg)
    director = Director(cfg, store)

    if not store.acquire_lock():
        return 0

    exit_code = 0
    processed = 0
    try:
        if not _recover_unpublished_jobs(store, audit) and cfg.auto_approve:
            # A truncated withdrawal record cannot safely be treated as approval.
            cfg = replace(cfg, auto_approve=False)
            print(
                "HELIOS: automatic approval paused: publication audit history is incomplete; "
                "explicit approval is required", file=sys.stderr,
            )
        store.recover_stale()
        ingested = ingest_external_queue(
            store,
            audit,
            file_roots=file_roots(cfg),
            accept_release_shorts=cfg.accept_release_shorts,
        )
        if ingested:
            audit.append("ingest.done", data={"count": ingested})

        if cfg.calliope_enabled and cfg.calliope_editorial_enabled:
            try:
                editorial = Calliope(cfg, store).run_editorial_if_due()
                if editorial.get("action") != "skipped":
                    audit.append("editorial.done", data=editorial)
            except Exception as exc:
                audit.append("editorial.error", data={"error": str(exc)})

        pending = store.list_jobs(status="pending")
        ordered = director.prioritize(pending)
        limit = max_jobs or cfg.max_uploads_per_day
        if pending and store.uploads_paused_until():
            # YouTube refused uploads for this channel: rendering again now would only be refused again.
            ordered, exit_code = [], 2

        for job in ordered[:limit]:
            if not store.can_upload_today(cfg.max_uploads_per_day):
                exit_code = 2
                break
            try:
                process_job(cfg, store, job, audit, director)
                processed += 1
                if job.status == "awaiting_approval":
                    notifier.notify_approval(job)
                elif job.status == "published" and cfg.auto_approve:
                    title = job.youtube.get("title", job.id)
                    print(
                        f"HELIOS: published\njob: {job.id}\ntitle: {title}\n"
                        f"watch: https://youtu.be/{job.video_id}",
                        flush=True,
                    )
            except DailyLimitReached:
                exit_code = 2
                break
            except Exception as exc:
                job.retries += 1
                err = f"{type(exc).__name__}: {exc}"
                upload_cap = "uploadLimitExceeded" in err or "uploadLimit" in err
                if upload_cap:
                    # The channel's upload cap, not this job's fault: keep it, and pause instead of
                    # re-rendering every cycle (2026-11-15: 12 renders in 40 min, each refused).
                    job.status = "pending"
                    exit_code = 2
                    until = store.pause_uploads(UPLOAD_LIMIT_PAUSE_SEC, err)
                    audit.append("upload.paused", job_id=job.id, data={"until": until, "reason": "uploadLimitExceeded"})
                elif job.retries >= cfg.max_job_retries:
                    job.status = "failed"
                    job.error = err
                    notifier.notify_failed(job)
                else:
                    job.status = "pending"
                store.update_job(job)
                audit.append("job.error", job_id=job.id, data={"error": err, "retries": job.retries})
                if upload_cap:
                    break

        if cfg.auto_approve and not cfg.dry_run:
            for job in store.list_jobs(status="awaiting_approval"):
                try:
                    _publish_job(cfg, store, job, audit, actor="auto")
                    title = job.youtube.get("title", job.id)
                    print(
                        f"HELIOS: published (backlog)\njob: {job.id}\ntitle: {title}\n"
                        f"watch: https://youtu.be/{job.video_id}",
                        flush=True,
                    )
                except Exception as exc:
                    audit.append(
                        "approve.error",
                        job_id=job.id,
                        data={"error": f"{type(exc).__name__}: {exc}"},
                    )
    finally:
        store.release_lock()

    # Refresh YouTube stats cache (lazy for monitor)
    if cfg.youtube_client_secret and cfg.youtube_token and not cfg.dry_run:
        try:
            yt = get_youtube(client_secret=cfg.youtube_client_secret, token_path=cfg.youtube_token)
            YoutubeStatsCache(cfg.data_dir / "youtube_stats.json").refresh(yt)
        except Exception:
            pass

    return exit_code if processed == 0 and exit_code else 0


def approve_job(cfg: HeliosConfig, job_id: str, *, actor: str = "operator") -> Job:
    store = QueueStore(cfg.data_dir, file_roots=file_roots(cfg))
    audit = AuditLog(cfg.data_dir / "audit.jsonl")
    job = store.get_job(job_id)
    if not job:
        raise ValueError(f"job not found: {job_id}")
    _publish_job(cfg, store, job, audit, actor=actor)
    return job


def unpublish_job(cfg: HeliosConfig, job_id: str, *, actor: str = "operator") -> Job:
    """public/unlisted → private (hide a bad auto-approve)."""
    store = QueueStore(cfg.data_dir, file_roots=file_roots(cfg))
    audit = AuditLog(cfg.data_dir / "audit.jsonl")
    with store.publication_lock(job_id):
        job = store.get_job(job_id)
        if not job:
            raise ValueError(f"job not found: {job_id}")
        if not job.video_id:
            raise ValueError(f"job has no video_id: {job_id}")
        if not cfg.youtube_client_secret or not cfg.youtube_token:
            raise FileNotFoundError("YOUTUBE_CLIENT_SECRET and YOUTUBE_TOKEN required")
        youtube = get_youtube(client_secret=cfg.youtube_client_secret, token_path=cfg.youtube_token)
        publish_video(youtube, job.video_id, "private")
        job.youtube["privacy"] = "private"
        # An operator withdrawal needs a fresh explicit approve, even with auto-approve enabled.
        job.status = "unpublished"
        store.update_job(job)
        state = store.load_upload_state()
        ep = job.vars.get("episode", job.id)
        if ep in state.get("videos", {}):
            state["videos"][ep]["privacy"] = "private"
            store.save_upload_state(state)
        audit.append("youtube.unpublished", job_id=job.id, actor=actor, data={"video_id": job.video_id})
        return job
