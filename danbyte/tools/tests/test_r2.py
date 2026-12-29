"""Copying the catalog to R2 (danbyte_lib.r2), against a bucket in memory."""
import datetime
import hashlib
import json

import pytest

from danbyte_lib import r2

DAY = datetime.date(2027, 1, 1)


class Memory:
    def __init__(self):
        self.rows, self.log = {}, []

    def files(self):
        return {k: hashlib.md5(v).hexdigest() for k, v in self.rows.items()}

    def read(self, key):
        return self.rows[key]

    def put(self, key, body):
        self.rows[key] = body
        self.log.append(key)

    def delete(self, key):
        del self.rows[key]


@pytest.fixture
def site(tmp_path):
    (tmp_path / "packs").mkdir()
    (tmp_path / "packs" / "a-1.zip").write_bytes(b"one")
    for name in r2.LISTS:
        (tmp_path / name).write_text("{}")
    return tmp_path


def test_lists_go_last_and_only_changes_are_copied(site):
    bucket = Memory()
    r2.sync(site, bucket, DAY)
    assert bucket.log == ["packs/a-1.zip", *r2.LISTS]
    bucket.log.clear()
    r2.sync(site, bucket, DAY)
    assert bucket.log == []
    (site / "packs.json").write_text('{"a": 2}')
    r2.sync(site, bucket, DAY)
    assert bucket.log == ["packs.json"]


def test_an_old_pack_stays_for_a_while(site):
    bucket = Memory()
    r2.sync(site, bucket, DAY)
    (site / "packs" / "a-1.zip").rename(site / "packs" / "a-2.zip")
    r2.sync(site, bucket, DAY + datetime.timedelta(days=60))
    assert "packs/a-1.zip" in bucket.rows
    assert json.loads(bucket.rows[r2.GONE]) == {"packs/a-1.zip": "2027-03-02"}
    r2.sync(site, bucket, DAY + datetime.timedelta(days=89))
    assert "packs/a-1.zip" in bucket.rows
    r2.sync(site, bucket, DAY + datetime.timedelta(days=90))
    assert "packs/a-1.zip" not in bucket.rows
    assert json.loads(bucket.rows[r2.GONE]) == {}


def test_one_that_comes_back_starts_over(site):
    bucket = Memory()
    r2.sync(site, bucket, DAY)
    zip_ = site / "packs" / "a-1.zip"
    zip_.unlink()
    r2.sync(site, bucket, DAY)
    zip_.write_bytes(b"one")
    r2.sync(site, bucket, DAY + datetime.timedelta(days=40))
    assert "packs/a-1.zip" in bucket.rows
    assert json.loads(bucket.rows[r2.GONE]) == {}


def test_half_a_catalog_touches_nothing(site):
    bucket = Memory()
    r2.sync(site, bucket, DAY)
    (site / "packs.json").unlink()
    bucket.log.clear()
    with pytest.raises(SystemExit):
        r2.sync(site, bucket, DAY)
    assert bucket.log == [] and len(bucket.rows) == 5


def test_what_a_browser_is_told():
    assert "immutable" in r2.headers("packs/a-1.zip")["Cache-Control"]
    assert r2.headers("packs/a-1.zip")["Content-Disposition"] == "attachment"
    assert r2.headers("community/all.zip")["Cache-Control"] == "public, max-age=3600"
    assert r2.headers("packs.json")["Cache-Control"] == "public, max-age=300"
    assert r2.headers("assets/x.glb")["Content-Type"] == "model/gltf-binary"
