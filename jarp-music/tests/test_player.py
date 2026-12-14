import asyncio
from pathlib import Path

import pytest

from bot.player import Entry, GuildPlayer, QueueFull, State
from bot.source import SourceError, TrackInfo


class FakeDownloader:
    """fetch() blocks until the test releases that key, so we can see what is downloading."""

    def __init__(self):
        self.started: list[str] = []
        self.cancelled: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.fail: set[str] = set()

    def release(self, *keys):
        for k in keys:
            self.gates.setdefault(k, asyncio.Event()).set()

    async def search(self, query):
        return TrackInfo(key=f"q_{query}", url=f"http://x/{query}", title=query, duration=60)

    async def fetch(self, info):
        self.started.append(info.key)
        gate = self.gates.setdefault(info.key, asyncio.Event())
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(info.key)
            raise
        if info.key in self.fail:
            raise SourceError("Video unavailable")
        return Path(f"/cache/{info.key}.opus")


class FakeVoice:
    def __init__(self):
        self.source = None
        self.after = None
        self.played: list[Path] = []
        self._paused = False

    def is_connected(self):
        return True

    def is_playing(self):
        return self.after is not None and not self._paused

    def is_paused(self):
        return self._paused

    def play(self, source, *, after):
        self.source = source
        self.after = after
        self.played.append(source)

    def finish(self, err=None):
        after, self.after = self.after, None
        self._paused = False
        after(err)

    stop = finish

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False


def track(key):
    return Entry(1, "tester", info=TrackInfo(key=key, url=f"http://x/{key}", title=key, duration=60))


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
def setup():
    dl = FakeDownloader()
    voice = FakeVoice()
    events = []

    async def notify(event, entry, detail):
        events.append((event, entry.title if entry else None))

    player = GuildPlayer(1, dl, notify=notify, prefetch=2, idle_timeout=60, make_source=lambda p, v: p)
    player.voice = voice
    return player, dl, voice, events


async def test_only_downloads_current_plus_prefetch(setup):
    player, dl, voice, _ = setup
    player.add([track(f"s{i}") for i in range(10)])
    await settle()
    # s0 is current; s1, s2 are prefetched; s3..s9 untouched.
    assert dl.started == ["s0", "s1", "s2"]
    await player.stop()


async def test_plays_in_order_and_prefetch_window_moves(setup):
    player, dl, voice, events = setup
    player.add([track("a"), track("b"), track("c"), track("d")])
    dl.release("a", "b", "c", "d")
    await settle()
    assert voice.played == [Path("/cache/a.opus")]
    voice.finish()
    await settle()
    assert voice.played[-1] == Path("/cache/b.opus")
    assert "d" in dl.started  # window moved forward when b started
    voice.finish()
    await settle()
    voice.finish()
    await settle()
    voice.finish()
    await settle()
    assert [p.stem for p in voice.played] == ["a", "b", "c", "d"]
    assert events[-1] == ("finished", None)
    await player.stop()


async def test_new_songs_go_after_existing_queue(setup):
    player, dl, voice, _ = setup
    player.add([track("p1"), track("p2"), track("p3")])  # e.g. a playlist
    player.add([track("single")])                         # then a !play
    assert [e.title for e in player.queue][-1] == "single"
    player.add([track("urgent")], front=True)             # !play_first
    assert player.queue[0].title == "urgent"
    await player.stop()


async def test_skip_while_downloading_moves_on(setup):
    player, dl, voice, events = setup
    player.add([track("slow"), track("next")])
    dl.release("next")
    await settle()
    assert player.current.title == "slow"
    assert player.skip()
    await settle()
    assert voice.played == [Path("/cache/next.opus")]
    assert "slow" in dl.cancelled
    await player.stop()


async def test_failed_download_is_reported_and_skipped(setup):
    player, dl, voice, events = setup
    dl.fail.add("broken")
    player.add([track("broken"), track("good")])
    dl.release("broken", "good")
    await settle()
    assert ("failed", "broken") in events
    assert voice.played == [Path("/cache/good.opus")]
    await player.stop()


async def test_remove_and_clear_cancel_unneeded_downloads(setup):
    player, dl, voice, _ = setup
    player.add([track("a"), track("b"), track("c"), track("d")])
    await settle()
    assert dl.started == ["a", "b", "c"]
    removed = player.remove(1)  # b, which was prefetching
    await settle()
    assert removed.title == "b"
    assert "b" in dl.cancelled
    assert "d" in dl.started  # d moved into the window
    player.clear()
    await settle()
    assert {"c", "d"} <= set(dl.cancelled)
    await player.stop()


async def test_shuffle_only_keeps_window_downloading(setup):
    player, dl, voice, _ = setup
    player.add([track(f"s{i}") for i in range(20)])
    await settle()
    player.shuffle()
    await settle()
    downloading = [e for e in player.queue if e.state == State.LOADING]
    assert len(downloading) <= 2
    assert all(e in player.queue[:2] for e in downloading)
    await player.stop()


async def test_unresolved_query_is_searched_when_it_comes_up(setup):
    player, dl, voice, _ = setup
    entries = [track("a")] + [Entry(1, "t", query=f"song {i}") for i in range(5)]
    player.add(entries)
    await settle()
    assert player.queue[0].info is not None  # first prefetched one got resolved
    assert player.queue[-1].info is None     # far ones are still just queries
    await player.stop()


async def test_queue_limit(setup):
    player, *_ = setup
    player.max_queue = 3
    with pytest.raises(QueueFull):
        player.add([track(str(i)) for i in range(4)])


async def test_idle_timeout_calls_on_idle():
    dl = FakeDownloader()
    left = asyncio.Event()

    async def notify(*a):
        pass

    async def on_idle():
        left.set()

    player = GuildPlayer(1, dl, notify=notify, on_idle=on_idle, idle_timeout=0.05, make_source=lambda p, v: p)
    player.voice = FakeVoice()
    player.start()
    await asyncio.wait_for(left.wait(), 2)
