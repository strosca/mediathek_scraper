"""A restart (update) interrupts running downloads; they must continue afterwards."""
import threading

import pytest

from app import db, downloader


@pytest.mark.parametrize("error", [downloader.Cancelled(), RuntimeError("ffmpeg Exit-Code -9")])
@pytest.mark.parametrize("by_user", [False, True])
def test_only_the_user_cancels_downloads(clean_db, monkeypatch, error, by_user):
    mid = db.execute("INSERT INTO media(key, kind, title, first_seen, last_seen) VALUES('a','film','A',1,1)").lastrowid
    iid = db.execute("INSERT INTO items(media_id, key, title, first_seen, last_seen) VALUES(?,'a','A',1,1)",
                     (mid,)).lastrowid
    did = downloader.enqueue(iid)
    m = downloader.DownloadManager()
    killed = []

    class Proc:
        kill = terminate = lambda self: killed.append(1)

    def run(job):
        m._procs[job] = Proc()
        if by_user:
            m.cancel(job)
        m.stop()
        raise error if not by_user else downloader.Cancelled()
    monkeypatch.setattr(m, "_run", run)
    t = threading.Thread(target=m._work, args=(0,))
    t.start()
    t.join(5)
    assert not t.is_alive() and killed

    def row():
        return tuple(db.query_one("SELECT status, attempts, error FROM downloads WHERE id=?", (did,)))
    if by_user:
        assert row()[0] == "cancelled"
        return
    assert row() == ("running", 1, None)
    again = downloader.DownloadManager()
    again._stop.set()  # only the clean-up at the start, no workers
    again.start()
    assert row() == ("queued", 0, None)
