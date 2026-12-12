import os
import sys
import tempfile
from pathlib import Path

# isolated data dir for the whole test session (must happen before importing app.*)
_tmp = Path(tempfile.mkdtemp(prefix="mvtest-"))
_cfg = _tmp / "config.toml"
_cfg.write_text(f'[app]\ndata_dir = "{(_tmp / "data").as_posix()}"\nlog_level = "WARNING"\n', encoding="utf-8")
os.environ["MEDIATHEK_CONFIG"] = str(_cfg)
os.environ["MEDIATHEK_NO_JOBS"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app import db  # noqa: E402

db.init_db()


@pytest.fixture
def clean_db():
    conn = db.get_conn()
    for t in ("downloads", "sources", "items", "media", "api_cache", "kv", "probes", "imdb_ratings"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("DELETE FROM settings WHERE key != 'session_secret'")
    conn.commit()
    from app import settings
    settings._cache = None
    yield
