import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import deliveries as d


QUEUE = "ab" * 16
TASK = "cd" * 16


def receipt(file, data=b"first"):
    file.write_bytes(data)
    return dict(path=str(file), name=file.name, size=len(data),
                sha256=hashlib.sha256(data).hexdigest())


class Deliveries(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = d.folder(self.root, "image", QUEUE, 1)
        self.manifest = self.path / "manifest.json"

    def test_preflight_and_slots(self):
        dest = self.root / "新目录" / "批量"
        self.assertEqual(d.validate_dest(str(dest)), dest)
        self.assertFalse(dest.exists())
        self.assertEqual(d.folder(dest, "video", QUEUE, 12), dest / "video" / QUEUE / "0012")
        file = self.path / "file"
        file.touch()
        for invalid in ("", None, "relative", self.root / "..", file, file / "sub"):
            with self.assertRaises(d.DeliveryError):
                d.validate_dest(invalid)
        for args in [("audio", QUEUE, 1), ("image", "../other", 1),
                     ("image", QUEUE, True), ("image", QUEUE, 0)]:
            with self.assertRaises(d.DeliveryError):
                d.folder(dest, *args)

    def test_media_and_no_overwrite(self):
        partial = self.path / "partial"
        partial.write_bytes(b"unfinished")
        self.assertIsNone(d.load(self.path, TASK))
        items = [dict(receipt(self.path / name), kind="image", index=idx,
                      source="private-source") for idx, name in enumerate(["图.png", "b.png"], 1)]
        result = d.commit(self.path, TASK, items)
        self.assertEqual(d.load(self.path, TASK), result)
        self.assertEqual([a["name"] for a in result], ["图.png", "b.png"])
        original = self.manifest.read_text(encoding="utf-8")
        self.assertNotIn("private-source", original)
        self.assertNotIn(self.root.name, original)
        with self.assertRaises(d.DeliveryError):
            d.commit(self.path, TASK, items[:1])
        with self.assertRaises(d.DeliveryError):
            d.load(self.path, "another")
        self.assertEqual(self.manifest.read_text(encoding="utf-8"), original)
        self.assertEqual(partial.read_bytes(), b"unfinished")

    def test_cloud(self):
        path = d.folder(self.root, "cloud", QUEUE, 2)
        item = receipt(path / "云端.zip", b"")
        result = d.commit(path, TASK, dict(local_path=item["path"], size=0, sha256=item["sha256"],
                                           ok=True, verified=True, cloud_path="/private/test"))
        self.assertEqual(d.load(path, TASK), [dict(item, kind="cloud")])
        self.assertEqual(result[0]["path"], item["path"])
        self.assertNotIn("private", (path / "manifest.json").read_text(encoding="utf-8"))

    def test_modified_or_missing(self):
        file = self.path / "one"
        item = receipt(file)
        d.commit(self.path, TASK, [item])
        for data in (b"other", b"more bytes", None):
            if data is None:
                file.unlink()
            else:
                file.write_bytes(data)
            with self.assertRaises(d.DeliveryError):
                d.load(self.path, TASK)

    def test_invalid_receipt_never_committed(self):
        item = receipt(self.path / "local")
        outside = receipt(self.root / "other")
        for entries in ([], [item, item], [outside], [dict(item, sha256="bad")],
                        [dict(item, size=False)], [dict(item, ok=False)]):
            with self.assertRaises(d.DeliveryError):
                d.commit(self.path, TASK, entries)
            self.assertFalse(self.manifest.exists())

    def test_invalid_manifest(self):
        item = receipt(self.path / "local")
        d.commit(self.path, TASK, [item])
        record = json.loads(self.manifest.read_text(encoding="utf-8"))
        for name in ("../local", "..\\local", "C:local", "local:stream", "manifest.json",
                     item["path"], None, "local."):
            record["artifacts"][0]["name"] = name
            self.manifest.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaises(d.DeliveryError):
                d.load(self.path, TASK)
        for raw in (b"null", b"[]", b"{", b"\xff"):
            self.manifest.write_bytes(raw)
            with self.assertRaises(d.DeliveryError):
                d.load(self.path, TASK)

    def test_hard_link(self):
        item = receipt(self.path / "linked")
        os.link(item["path"], self.root / "original")
        with self.assertRaises(d.DeliveryError):
            d.commit(self.path, TASK, [item])

    def test_directory_redirection(self):
        link = self.root / "link"
        if os.name == "nt":
            # Unlike symlinks, junctions work without a developer-mode privilege.
            import _winapi
            _winapi.CreateJunction(str(self.path), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(self.path, target_is_directory=True)
        with self.assertRaises(d.DeliveryError):
            d.validate_dest(link / "child")
        with self.assertRaises(d.DeliveryError):
            d.folder(link, "cloud", QUEUE, 2)
        self.assertFalse((self.path / "cloud").exists())

    def test_file_symlinks(self):
        from unittest.mock import patch
        import stat
        item = receipt(self.path / "local")
        original = Path.lstat
        symlink = os.stat_result((stat.S_IFLNK,) + (0,) * 9)
        for target in (self.manifest, Path(item["path"])):
            with patch.object(Path, "lstat", lambda p: symlink if p == target else original(p)):
                with self.assertRaises(d.DeliveryError):
                    if target == self.manifest:
                        d.load(self.path, TASK)
                    else:
                        d.commit(self.path, TASK, [item])


if __name__ == "__main__":
    unittest.main()
