"""Director prioritization and schedule tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from helios.config import HeliosConfig, LlmConfig
from helios.director import Director
from helios.queue import Job, QueueStore


def _cfg(tmp_path: Path) -> HeliosConfig:
    return HeliosConfig(
        data_dir=tmp_path,
        config_path=tmp_path / "cfg.yaml",
        dry_run=True,
        channel_handle="@test",
        default_category="28",
        default_language="en",
        max_uploads_per_day=9,
        max_job_retries=2,
        asset_roots=[],
        templates_dir=tmp_path / "templates",
        promo_materials_dir=None,
        github_owner="alexar76",
        repos_allowlist=[],
        webhook_url="",
        notify_on_status=[],
        worker_poll_interval_sec=300,
        llm=LlmConfig(),
        director_enabled=False,
        calliope_enabled=False,
        calliope_editorial_enabled=False,
        calliope_scout_interval_days=3,
        calliope_weekly_enqueue_quota=3,
        calliope_scout_ideas_per_run=5,
        calliope_auto_enqueue_per_run=1,
        calliope_backfill_pause_threshold=8,
        mnemosyne_path=None,
        youtube_client_secret=None,
        youtube_token=None,
        api_key="",
        http_port=8791,
    )


def test_prioritize_creator_before_backfill_release_last(tmp_path: Path) -> None:
    store = QueueStore(tmp_path)
    director = Director(_cfg(tmp_path), store)
    jobs = [
        Job(id="j1", idempotency_key="a", status="pending", template="release-short", phase="steady", created_at="2026-01-02"),
        Job(id="j2", idempotency_key="b", status="pending", template="promo-backfill", phase="backfill", vars={"episode": "E10"}, created_at="2026-01-01"),
        Job(id="j3", idempotency_key="c", status="pending", template="calliope-episode", phase="creator", created_at="2026-01-03"),
        Job(id="j4", idempotency_key="d", status="pending", template="theoros-short", phase="creator", created_at="2026-01-04"),
    ]
    ordered = director.prioritize(jobs)
    assert ordered[0].template == "theoros-short"
    assert ordered[1].template == "calliope-episode"
    assert ordered[2].phase == "backfill"
    assert ordered[-1].template == "release-short"


def test_review_metadata_fail_open_without_llm(tmp_path: Path) -> None:
    store = QueueStore(tmp_path)
    director = Director(_cfg(tmp_path), store)
    job = Job(id="j", idempotency_key="k", status="pending", template="release-short", youtube={"title": "test"})
    review = director.review_metadata(job)
    assert review["approve"] is True


def test_schedule_summary_backfill_phase(tmp_path: Path) -> None:
    store = QueueStore(tmp_path)
    store.enqueue(template="promo-backfill", vars={"episode": "E10"}, idempotency_key="bf:1", phase="backfill")
    director = Director(_cfg(tmp_path), store)
    sched = director.schedule_summary()
    assert sched["phase"] == "backfill"
    assert sched["pending_backfill"] == 1


def test_review_sees_the_whole_description_not_a_cut_link(tmp_path: Path) -> None:
    """2026-11-08: a 505-char description reached the reviewer cut at 500, mid-URL, and was blocked."""
    store = QueueStore(tmp_path)
    director = Director(_cfg(tmp_path), store)
    seen = []

    class Stub:
        def json_chat(self, messages):
            seen.append(messages[-1]["content"])
            return {"approve": True, "reason": "ok", "priority": 50}

    director.llm = Stub()
    portal = "https://oracles.modelmarket.dev"
    desc = "x" * 440 + " Open the family portal for seventeen oracles: " + portal
    assert len(desc) > 500
    job = Job(id="j", idempotency_key="k", status="pending", template="calliope-episode",
              youtube={"title": "t", "description": desc})
    assert director.review_metadata(job)["approve"] is True
    assert seen[0].split()[-1] == portal


def test_overlong_description_is_cut_at_a_space_and_labelled() -> None:
    from helios.director import REVIEW_DESCRIPTION_MAX, description_for_review

    desc = ("word " * 2000) + "https://oracles.modelmarket.dev/platon/umbral"
    out = description_for_review(desc)
    assert len(out) <= REVIEW_DESCRIPTION_MAX + 80
    assert out.endswith("[description continues; shortened for this review, not in the video]")
    assert "https://oracles.modelmarke " not in out


def test_script_description_over_the_cap_keeps_whole_links() -> None:
    from helios.calliope import _cut_on_space

    text = "a" * 3970 + " see https://oracles.modelmarket.dev/platon/umbral"
    out = _cut_on_space(text, 4000)
    assert len(out) <= 4000 and out.endswith(" see")
    assert _cut_on_space("short https://x.dev", 4000) == "short https://x.dev"
    exact = "b" * 3990 + " https://x"     # exactly 4000: unchanged
    assert _cut_on_space(exact, 4000) == exact
