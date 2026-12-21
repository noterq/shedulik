import base64
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from documents_store import Documents, export_documents
from background import Publisher


class TestStore(unittest.TestCase):
    def test_migration(self):
        with TemporaryDirectory() as root:
            old = Documents(root, root)
            old.save("day.json", {"пара": 1})
            new = Documents(root, root, True)
            self.assertEqual(new.load("day.json", None), {"пара": 1})
            new.save("day.json", {"пара": 2})
            new.db.close()
            again = Documents(root, root, True)
            self.assertEqual(again.load("day.json", None), {"пара": 2})
            again.db.close()
            target = Path(root, "export")
            export_documents(root, target)
            self.assertEqual(Documents(target, target).load("day.json", None), {"пара": 2})
            with self.assertRaises(FileExistsError):
                export_documents(root, target)
            self.assertEqual(old.load("day.json", None), {"пара": 1})

    def test_failed_replace(self):
        with TemporaryDirectory() as root:
            doc = Documents(root, root)
            doc.save("day.json", [1])
            with patch("documents_store.os.replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    doc.save("day.json", [2])
            self.assertEqual(doc.load("day.json", None), [1])
            self.assertEqual(len(list(Path(root).iterdir())), 1)


class TestSync(unittest.IsolatedAsyncioTestCase):
    async def test_skip_duplicate(self):
        from unittest.mock import AsyncMock
        pub = Publisher("example/test", "dummy", lambda: {"a": 1})
        session = MagicMock()
        res = session.get.return_value.__aenter__.return_value
        res.raise_for_status = MagicMock()
        session.put.return_value.__aenter__.return_value.raise_for_status = MagicMock()
        res.status = 200
        res.json = AsyncMock(return_value={"sha":"a", "content":base64.b64encode(b'{"a":1}').decode()})
        await pub.publish(session)
        session.put.assert_not_called()
        res.json.return_value["content"] = ""
        await pub.publish(session)
        self.assertEqual(session.put.call_args.kwargs["json"]["sha"], "a")
        pub.request()
        pub.request()
        self.assertTrue(pub.pending.is_set())
