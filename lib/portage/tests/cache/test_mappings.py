# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

from portage.cache import volatile
from portage.cache.mappings import ProtectedDict, UserDict, slot_dict_class
from portage.tests import TestCase


class MappingsTestCase(TestCase):
    def testUserDict(self):
        d = UserDict(a=1)
        d.update({"b": 2})
        d.update([("c", 3)])
        self.assertEqual(sorted(d.keys()), ["a", "b", "c"])
        self.assertEqual(sorted(d.items()), [("a", 1), ("b", 2), ("c", 3)])
        self.assertEqual(sorted(d.values()), [1, 2, 3])

        other = UserDict()
        other.update(d)
        self.assertEqual(dict(other.items()), {"a": 1, "b": 2, "c": 3})

    def testUpdateKeysOnly(self):
        class KeysOnly:
            def keys(self):
                return ["a"]

            def __getitem__(self, k):
                return 1

        d = UserDict()
        d.update(KeysOnly())
        self.assertEqual(dict(d.items()), {"a": 1})

    def testProtectedDict(self):
        orig = {"a": 1, "b": 2}
        d = ProtectedDict(orig)
        d["c"] = 3
        del d["a"]
        self.assertEqual(sorted(d.items()), [("b", 2), ("c", 3)])
        self.assertEqual(sorted(d.values()), [2, 3])
        self.assertEqual(orig, {"a": 1, "b": 2})

    def testSlotDict(self):
        d = slot_dict_class(("a", "b", "c"))(a=1)
        d.update({"b": 2})
        d.update(UserDict(c=3))
        self.assertEqual(len(d), 3)
        self.assertEqual(sorted(d.keys()), ["a", "b", "c"])
        self.assertEqual(sorted(d.items()), [("a", 1), ("b", 2), ("c", 3)])
        self.assertEqual(sorted(d.values()), [1, 2, 3])
        self.assertEqual(repr(d.copy()), repr(dict(d)))

        popped = dict(d.popitem() for _ in range(3))
        self.assertEqual(popped, {"a": 1, "b": 2, "c": 3})
        self.assertEqual(len(d), 0)
        self.assertRaises(KeyError, d.popitem)

    def testCacheDatabase(self):
        db = volatile.database("/", "test", ("EAPI",))
        db["cat/pkg-1"] = {"EAPI": "8", "_mtime_": 1, "_eclasses_": {}}
        self.assertEqual(list(db.keys()), ["cat/pkg-1"])
        self.assertEqual([k for k, v in db.items()], ["cat/pkg-1"])
        self.assertEqual(dict(db.items())["cat/pkg-1"]["EAPI"], "8")
