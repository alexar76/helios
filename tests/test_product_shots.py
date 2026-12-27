"""Product screens per segment and no repeat of the last episodes' product (2026-12-17)."""

from __future__ import annotations

from pathlib import Path

import yaml

from helios.calliope import Calliope, Pitch, parse_script
from helios.queue import QueueStore
from helios.visuals_catalog import product_shots
from tests.test_editorial import _cfg, _kb


def _script(repo: str, n: int):
    return parse_script({
        "title": "T", "topic": "t", "repos": [repo],
        "segments": [{"vo": f"Line {i}.", "caption": f"C{i}",
                      "visual": {"type": "image", "path": "hero-demo-preview.gif"}} for i in range(n)],
    })


def test_product_shots_only_this_repo_and_images(tmp_path: Path) -> None:
    for name in ("argus-shot-02.png", "argus-shot-01.png", "argus-shot-03.txt", "metis-shot-01.png"):
        (tmp_path / name).write_bytes(b"x")
    other = tmp_path / "b"
    other.mkdir()
    (other / "argus-shot-01.png").write_bytes(b"x")
    assert product_shots("alexar76/argus", [tmp_path, other, tmp_path / "missing"]) == [
        "argus-shot-01.png", "argus-shot-02.png"]
    assert product_shots("", [tmp_path]) == []


def test_each_segment_gets_its_own_screen(tmp_path: Path) -> None:
    kb = tmp_path / "kb.json"
    _kb(kb)
    assets = tmp_path / "assets"
    assets.mkdir()
    for i in (1, 2):
        (assets / f"argus-shot-0{i}.png").write_bytes(b"x")
    muse = Calliope(_cfg(tmp_path, kb, asset_roots=[assets]), QueueStore(tmp_path / "data", file_roots=[]))
    paths = [s["visual"]["path"] for s in muse.diversify_visuals(_script("argus", 3)).segments]
    assert paths == ["argus-shot-01.png", "argus-shot-02.png", "argus-shot-01.png"]
    # No shots for the product: the script keeps what parse_script chose.
    before = [s["visual"]["path"] for s in _script("platon", 2).segments]
    assert [s["visual"]["path"] for s in muse.diversify_visuals(_script("platon", 2)).segments] == before


def _screens(tmp: Path, *repos: str, n: int = 4) -> Path:
    assets = tmp / "assets"
    assets.mkdir(exist_ok=True)
    for repo in repos:
        for i in range(1, n + 1):
            (assets / f"{repo}-shot-{i:02d}.jpg").write_bytes(b"x")
    return assets


def _episode(store: QueueStore, tmp: Path, i: int, repo: str, status: str = "published",
             images: tuple[str, ...] = ()) -> None:
    sp = tmp / "data" / "scripts" / f"s{i}.yaml"
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(yaml.safe_dump({"meta": {"repos": [repo]}, "segments": [{"visual": {"path": n}} for n in images]}),
                  encoding="utf-8")
    job = store.enqueue(template="calliope-episode", vars={"topic": f"t{i}"}, youtube={"title": f"E{i}"},
                        idempotency_key=f"k{i}", source="calliope-editorial", script_path=str(sp), phase="creator")
    if status != "pending":
        job.status = status
        store.update_job(job)


def test_the_last_episodes_product_is_not_enqueued_again(tmp_path: Path, monkeypatch) -> None:
    kb = tmp_path / "kb.json"
    _kb(kb)
    store = QueueStore(tmp_path / "data", file_roots=[])
    muse = Calliope(_cfg(tmp_path, kb, asset_roots=[_screens(tmp_path, "argus", "platon", "acex")]), store)
    _episode(store, tmp_path, 1, "platon")
    _episode(store, tmp_path, 2, "argus")
    _episode(store, tmp_path, 3, "metis", status="skipped")
    assert [e["repo"] for e in muse.recent_episodes()] == ["argus", "platon"]
    monkeypatch.setattr(muse, "scout", lambda limit: [
        Pitch(topic="a", hook="", repos=["alexar76/argus"], query="a", priority=90),
        Pitch(topic="b", hook="", repos=["platon"], query="b", priority=80),
        Pitch(topic="c", hook="", repos=["acex"], query="c", priority=70)])
    written: list[str] = []
    monkeypatch.setattr(muse, "write", lambda topic, query=None, repo=None: written.append(repo) or _script(repo, 3))
    monkeypatch.setattr(muse, "enqueue", lambda script, source="": "job_x")
    result = muse.run_editorial_if_due(force=True)
    assert written == ["acex"] and result["skipped_recent_repos"] == 2 and result["job_ids"] == ["job_x"]


HERO = "alien-monitor-hero.gif"


def _muse(tmp_path: Path, monkeypatch, pitches: list[str], assets: Path):
    kb = tmp_path / "kb.json"
    _kb(kb)
    store = QueueStore(tmp_path / "data", file_roots=[])
    muse = Calliope(_cfg(tmp_path, kb, asset_roots=[assets]), store)
    monkeypatch.setattr(muse, "scout", lambda limit: [
        Pitch(topic=r, hook="", repos=[r], query=r, priority=90 - i) for i, r in enumerate(pitches)])
    monkeypatch.setattr(muse, "enqueue", lambda script, source="": script.repos[0])
    return muse, store


def test_a_product_without_its_own_screens_is_not_made(tmp_path: Path, monkeypatch) -> None:
    """2026-12-23 and 12-26: alien-monitor, then aicom, both on the shared alien-monitor hero."""
    assets = _screens(tmp_path, "metis")
    _screens(tmp_path, "skopos", n=2)                       # two screens are too few for a five-line episode
    muse, _ = _muse(tmp_path, monkeypatch, ["aicom", "skopos", "metis"], assets)
    monkeypatch.setattr(muse, "write", lambda topic, query=None, repo=None: muse.diversify_visuals(_script(repo, 4)))
    result = muse.run_editorial_if_due(force=True)
    assert result["job_ids"] == ["metis"] and result["skipped_no_screens"] == ["aicom", "skopos"]


def test_nothing_is_made_when_no_pitch_has_screens(tmp_path: Path, monkeypatch) -> None:
    muse, _ = _muse(tmp_path, monkeypatch, ["aicom", "acex"], _screens(tmp_path, "metis"))
    result = muse.run_editorial_if_due(force=True)
    assert result["action"] == "scout_only" and result["job_ids"] == []


def test_images_of_the_last_episodes_are_not_shown_again(tmp_path: Path, monkeypatch) -> None:
    muse, store = _muse(tmp_path, monkeypatch, ["aicom", "metis"], _screens(tmp_path, "aicom", "metis"))
    _episode(store, tmp_path, 1, "alien-monitor", images=(HERO,) * 5)
    # Another product, the same picture: a repeat, whether it opens the episode or fills most of it.
    own = "metis-shot-01.jpg"
    for images, repeats in (((HERO, own, own), True), ((own, HERO, HERO), True), ((own, own, HERO), False)):
        script = _script("aicom", 3)
        for seg, name in zip(script.segments, images, strict=True):
            seg["visual"] = {"type": "image", "path": name}
        assert muse.repeats_recent_images(script) is repeats, images
    monkeypatch.setattr(muse, "write", lambda topic, query=None, repo=None:
                        _script("aicom", 3) if repo == "aicom" else muse.diversify_visuals(_script(repo, 3)))
    monkeypatch.setattr(muse, "repeats_recent_images", lambda script: script.repos[0] == "aicom")
    result = muse.run_editorial_if_due(force=True)
    assert result["skipped_same_images"] == ["aicom"] and result["job_ids"] == ["metis"]


def test_a_products_next_episode_opens_with_another_screen(tmp_path: Path, monkeypatch) -> None:
    muse, store = _muse(tmp_path, monkeypatch, [], _screens(tmp_path, "metis"))
    first = [s["visual"]["path"] for s in muse.diversify_visuals(_script("metis", 3)).segments]
    assert first[0] == "metis-shot-01.jpg"
    _episode(store, tmp_path, 1, "metis", images=tuple(first))
    second = [s["visual"]["path"] for s in muse.diversify_visuals(_script("metis", 3)).segments]
    assert second == ["metis-shot-02.jpg", "metis-shot-03.jpg", "metis-shot-04.jpg"]


def test_the_asked_product_stays_first_in_the_script(tmp_path: Path, monkeypatch) -> None:
    muse, _ = _muse(tmp_path, monkeypatch, [], _screens(tmp_path, "metis"))

    class Llm:
        def json_chat(self, messages):
            return {"title": "T", "topic": "t", "repos": ["aicom", "metis"], "segments": [{"vo": "Line.", "caption": "C"}] * 3}
    monkeypatch.setattr(muse, "_require_llm", lambda: Llm())
    script = muse.write(topic="t", repo="metis")
    assert script.repos == ["metis", "aicom"]
    assert [s["visual"]["path"] for s in script.segments][0] == "metis-shot-01.jpg"
