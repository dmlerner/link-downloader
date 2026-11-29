import base64
import json
import sys
from pathlib import Path

import shlex

import pytest

from ldl import cli, torrents
from ldl.torrents import info_hash

FAKE = Path(__file__).parent / "fake_qbittorrent.py"
FAKE_CMD = shlex.join([sys.executable, str(FAKE)])


def h(n: int) -> str:
    return f"{n:040x}"


def magnet(hash_: str, name: str = "x") -> str:
    return f"magnet:?xt=urn:btih:{hash_}&dn={name}&tr=udp%3A%2F%2Ftracker.example%3A1337"


# --- hash parsing ---


def test_hash_hex_lower_and_upper():
    lo = "0123456789abcdef0123456789abcdef01234567"
    assert info_hash(magnet(lo)) == lo
    assert info_hash(magnet(lo.upper())) == lo
    assert info_hash("MAGNET:?XT=urn:btih:" + lo.upper()) == lo


def test_hash_base32():
    raw = bytes(range(20))
    b32 = base64.b32encode(raw).decode()
    assert len(b32) == 32
    assert info_hash(magnet(b32)) == raw.hex()
    assert info_hash(magnet(b32.lower())) == raw.hex()


def test_hash_missing_or_bad():
    assert info_hash("magnet:?dn=nothing") is None
    assert info_hash(magnet("z" * 40)) is None
    assert info_hash(magnet("abc")) is None
    assert info_hash("https://a.example/x.torrent") is None
    # a v2-only magnet has no btih
    assert info_hash("magnet:?xt=urn:btmh:1220" + "a" * 64) is None
    # btih found after another xt
    assert info_hash("magnet:?xt=urn:btmh:1220aa&xt=urn:btih:" + h(5)) == h(5)


# --- the CLI against the fake client ---


@pytest.fixture
def fake(tmp_path, monkeypatch):
    backup = tmp_path / "BT_backup"
    backup.mkdir()
    log = tmp_path / "fake.log"
    monkeypatch.setenv("LDL_QBT_BACKUP_DIR", str(backup))
    monkeypatch.setenv("LDL_TORRENT_CMD", FAKE_CMD)
    monkeypatch.setenv("LDL_FAKE_LOG", str(log))
    monkeypatch.delenv("LDL_FAKE_DROP", raising=False)
    monkeypatch.delenv("LDL_FAKE_EXIT", raising=False)
    monkeypatch.setattr(torrents, "BATCH_PAUSE", 0)
    monkeypatch.setattr(torrents, "CONFIRM_TIMEOUT", 1.0)

    class F:
        dir = backup

        @staticmethod
        def calls():
            if not log.exists():
                return []
            return [json.loads(l) for l in log.read_text().splitlines()]

    return F


def run(capsys, tmp_path, links, *opts):
    lst = tmp_path / "links.txt"
    lst.write_text("\n".join(links) + "\n")
    code = cli.main([str(lst), *opts])
    out, err = capsys.readouterr()
    return code, out, err


def test_hands_over_in_batches_of_10(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    links = [magnet(h(i).upper(), f"n{i}") for i in range(1, 24)]
    code, out, err = run(capsys, tmp_path, links)
    assert code == 0, err
    calls = fake.calls()
    assert [len(c["args"]) - 2 for c in calls] == [10, 10, 3]
    for c in calls:
        assert c["args"][:2] == ["--skip-dialog=true", "--add-paused=false"]
        assert c["display"] == ":0"
    assert [a for c in calls for a in c["args"][2:]] == links
    assert "23 handed to qBittorrent and added and started" in err
    assert sorted(p.name for p in fake.dir.iterdir()) == sorted(f"{h(i)}.fastresume" for i in range(1, 24))


def test_keeps_existing_display(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":7")
    assert run(capsys, tmp_path, [magnet(h(1))])[0] == 0
    assert fake.calls()[0]["display"] == ":7"


def test_skips_hashes_already_in_client(fake, capsys, tmp_path):
    (fake.dir / f"{h(1)}.fastresume").write_bytes(b"x")
    (fake.dir / f"{h(2)}.fastresume").write_bytes(b"x")
    links = [magnet(h(1).upper()), magnet(h(2)), magnet(h(3))]
    code, out, err = run(capsys, tmp_path, links)
    assert code == 0, err
    assert [c["args"][2:] for c in fake.calls()] == [[magnet(h(3))]]
    assert "2 already in qBittorrent" in err
    assert "1 handed to qBittorrent" in err


def test_nothing_new_means_no_call(fake, capsys, tmp_path):
    (fake.dir / f"{h(1)}.fastresume").write_bytes(b"x")
    code, out, err = run(capsys, tmp_path, [magnet(h(1))])
    assert code == 0
    assert fake.calls() == []


def test_same_hash_twice_handed_once(fake, capsys, tmp_path):
    code, out, err = run(capsys, tmp_path, [magnet(h(1), "a"), magnet(h(1).upper(), "b")])
    assert code == 0
    assert [c["args"][2:] for c in fake.calls()] == [[magnet(h(1), "a")]]


@pytest.mark.parametrize(
    "opts, flags",
    [
        (["--paused"], ["--skip-dialog=true", "--add-paused=true"]),
        (["--save-path", "/zfs/x y"], ["--skip-dialog=true", "--add-paused=false", "--save-path=/zfs/x y"]),
        (["--category", "lez"], ["--skip-dialog=true", "--add-paused=false", "--category=lez"]),
    ],
)
def test_option_flags(fake, capsys, tmp_path, opts, flags):
    code, out, err = run(capsys, tmp_path, [magnet(h(1))], *opts)
    assert code == 0, err
    assert fake.calls()[0]["args"] == [*flags, magnet(h(1))]


def test_torrent_cmd_option_beats_env(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LDL_TORRENT_CMD", "/nonexistent/qbt")
    code, out, err = run(capsys, tmp_path, [magnet(h(1))], "--torrent-cmd", FAKE_CMD)
    assert code == 0, err
    assert len(fake.calls()) == 1


def test_hash_that_never_appears_fails(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LDL_FAKE_DROP", h(2))
    code, out, err = run(capsys, tmp_path, [magnet(h(1)), magnet(h(2))])
    assert code == 1
    assert "1 handed to qBittorrent" in err
    assert f"not in qBittorrent after 1 s ({h(2)})" in err


def test_client_error_fails_batch(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LDL_FAKE_EXIT", "3")
    code, out, err = run(capsys, tmp_path, [magnet(h(1))])
    assert code == 1
    assert "client exited 3" in err


def test_torrent_urls_done_on_exit_0(fake, capsys, tmp_path):
    links = ["https://a.example/one.torrent", magnet(h(1))]
    code, out, err = run(capsys, tmp_path, links)
    assert code == 0, err
    handed = [a for c in fake.calls() for a in c["args"][2:]]
    assert sorted(handed) == sorted(links)


def test_dry_run_hands_over_nothing(fake, capsys, tmp_path):
    links = [magnet(h(1)), "https://a.example/one.torrent"]
    code, out, err = run(capsys, tmp_path, links, "--dry-run")
    assert code == 0
    assert out.split() == links
    assert fake.calls() == []
    assert list(fake.dir.iterdir()) == []


# --- starting the real client (no process is started here) ---


def test_launch_only_checked_for_real_qbittorrent(monkeypatch):
    monkeypatch.setattr(torrents, "client_running", lambda: pytest.fail("should not check"))
    assert torrents.ensure_running([sys.executable, str(FAKE)])


def test_running_client_not_started_again(monkeypatch):
    monkeypatch.setattr(torrents, "client_running", lambda: True)
    monkeypatch.setattr(torrents.subprocess, "Popen", lambda *a, **k: pytest.fail("should not start"))
    assert torrents.ensure_running(["/usr/bin/qbittorrent"])


def test_starts_detached_and_waits(monkeypatch, tmp_path):
    started = {}
    state = {"up": False}

    def popen(argv, **kw):
        started["argv"] = argv
        started["env"] = kw["env"]
        started["session"] = kw.get("start_new_session")
        state["up"] = True

    monkeypatch.setattr(torrents.subprocess, "Popen", popen)
    monkeypatch.setattr(torrents, "client_running", lambda: state["up"])
    monkeypatch.setattr(torrents, "_ipc_socket_since", lambda t0: state["up"])
    monkeypatch.setattr(torrents.time, "sleep", lambda s: None)
    monkeypatch.delenv("DISPLAY", raising=False)
    assert torrents.ensure_running(["qbittorrent"])
    assert started["argv"] == ["setsid", "qbittorrent"]
    assert started["env"]["DISPLAY"] == ":0"
    assert started["session"]


def test_start_that_never_comes_up_fails_all(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LDL_QBT_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("LDL_TORRENT_CMD", "qbittorrent")
    monkeypatch.setattr(torrents, "ensure_running", lambda cmd: False)
    run_called = []
    monkeypatch.setattr(torrents.subprocess, "run", lambda *a, **k: run_called.append(a))
    lst = tmp_path / "l.txt"
    lst.write_text(magnet(h(1)) + "\n")
    assert cli.main([str(lst)]) == 1
    assert run_called == []
    assert "qBittorrent not running" in capsys.readouterr().err


def test_missing_client_tried_once(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LDL_TORRENT_CMD", "/nonexistent/qbt")
    calls = []
    real_run = torrents.subprocess.run
    monkeypatch.setattr(torrents.subprocess, "run", lambda *a, **k: calls.append(a) or real_run(*a, **k))
    code, out, err = run(capsys, tmp_path, [magnet(h(i)) for i in range(1, 25)])
    assert code == 1
    assert len(calls) == 1
    assert err.count("cannot run /nonexistent/qbt") == 24
