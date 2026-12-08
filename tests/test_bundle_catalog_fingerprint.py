"""本地目录补丁保留官方hash，但索引必须随真实JSON内容失效。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from astral_party_auto.modkit.bundles import _active_names_for_dirs, bundle_source_key


class CatalogFingerprintTests(unittest.TestCase):
    def test_active_names_prefers_newest_catalog_across_directories(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            client_dir = root / "client" / "AssetBundles"
            user_dir = root / "user" / "AssetBundles"
            client_dir.mkdir(parents=True)
            user_dir.mkdir(parents=True)
            old_cat = client_dir.parent / "catalog_3.2.0.json"
            new_cat = user_dir.parent / "catalog_3.3.0.json"
            old_cat.write_text('{"m_InternalIds": ["a/old.bundle"]}', encoding="utf-8")
            new_cat.write_text('{"m_InternalIds": ["a/new_card.bundle"]}', encoding="utf-8")
            os.utime(old_cat, (1_700_000_000, 1_700_000_000))
            os.utime(new_cat, (1_800_000_000, 1_800_000_000))
            self.assertEqual(_active_names_for_dirs((client_dir, user_dir)), {"new_card.bundle"})

    def test_official_hash_and_timestamp_do_not_hide_changed_catalog_content(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            bundles = folder / "AssetBundles"
            bundles.mkdir()
            catalog = folder / "catalog_3.2.0.json"
            catalog.write_bytes(b'{"same_length":"a"}')
            (folder / "catalog_3.2.0.hash").write_text("official-version", encoding="ascii")
            stamp = catalog.stat()
            first = bundle_source_key((bundles,))
            catalog.write_bytes(b'{"same_length":"b"}')
            os.utime(catalog, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            second = bundle_source_key((bundles,))
            self.assertNotEqual(first, second)
            self.assertEqual((folder / "catalog_3.2.0.hash").read_text(), "official-version")
