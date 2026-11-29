import pytest


@pytest.fixture(autouse=True)
def _never_touch_real_qbittorrent(tmp_path_factory, monkeypatch):
    """No test may reach Alex's qBittorrent, or download with yt-dlp or gallery-dl: point
    every test at dead commands and an empty BT_backup. Tests that want a fake override them."""
    monkeypatch.setenv("LDL_TORRENT_CMD", "/bin/false")
    monkeypatch.setenv("LDL_YTDLP_CMD", "/bin/false")
    monkeypatch.setenv("LDL_GALLERYDL_CMD", "/bin/false")
    monkeypatch.setenv("LDL_QBT_BACKUP_DIR", str(tmp_path_factory.mktemp("BT_backup")))
