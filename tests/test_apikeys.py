"""Named, expiring API keys for `tai serve` (`tai keys`), and the server checking them."""

import time
from datetime import date, datetime, timedelta

import pytest
from click.testing import CliRunner

from tai.apikeys import Expiry, KeyProblem, KeyRing, digest
from tai.cli import cli
from tai.db import Store


@pytest.fixture
def ring():
    return KeyRing(Store(":memory:").conn)


def test_a_new_key_is_checked_by_name_and_only_its_hash_is_stored(ring):
    key = ring.add("laptop", Expiry())
    assert ring.check(key).name == "laptop"
    stored = ring.conn.execute("SELECT digest FROM api_key").fetchone()[0]
    assert stored == digest(key) and key not in stored
    assert ring.all()[0].last_used_at is not None


def test_unknown_expired_and_removed_keys_are_refused(ring):
    old = ring.add("old", Expiry(time.time() - 1))
    gone = ring.add("gone", Expiry())
    ring.remove("gone")
    assert ring.check("tai_nope").problem == "Missing or wrong API key."
    assert ring.check(old).name is None and "'old' has expired" in ring.check(old).problem
    assert ring.check(gone).name is None


def test_names_are_unique(ring):
    ring.add("a", Expiry())
    with pytest.raises(KeyProblem, match="exists"):
        ring.add("a", Expiry())


def test_expiry_forms():
    now = time.time()
    assert Expiry.parse("never") == Expiry()
    assert abs(Expiry.parse("30d").at - (now + 30 * 86400)) < 5
    assert abs(Expiry.parse("12h").at - (now + 12 * 3600)) < 5
    tomorrow = date.today() + timedelta(days=1)
    end = datetime.combine(tomorrow + timedelta(days=1), datetime.min.time()).timestamp()
    assert Expiry.parse(tomorrow.isoformat()).at == end  # valid through that day
    for bad in ("soon", "0d", "2001-01-01"):
        with pytest.raises(KeyProblem):
            Expiry.parse(bad)


def test_names_must_fit_a_url_segment(ring):
    for bad in ("a/b", "", "x" * 65, "TAI_API_KEY", "with space"):
        with pytest.raises(KeyProblem, match="key name"):
            ring.add(bad, Expiry())


def test_cli_add_list_rm(tmp_path, monkeypatch):
    monkeypatch.setenv("TAI_HOME", str(tmp_path))
    monkeypatch.delenv("TAI_API_KEY", raising=False)  # on the server no key is needed
    monkeypatch.delenv("TAI_URL", raising=False)
    r = CliRunner()
    added = r.invoke(cli, ["keys", "add", "phone", "--expires", "7d"])
    assert added.exit_code == 0 and added.stdout.strip().startswith("tai_")
    assert "on this machine" in added.stderr  # direct mode says whose keys these are
    listed = r.invoke(cli, ["keys"])
    assert "phone" in listed.stdout and "-" in listed.stdout
    assert r.invoke(cli, ["keys", "add", "phone"]).exit_code != 0
    assert r.invoke(cli, ["keys", "rm", "phone"]).exit_code == 0
    assert r.invoke(cli, ["keys", "rm", "phone"]).exit_code != 0
