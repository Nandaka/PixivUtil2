# -*- coding: UTF-8 -*-
import os
import sys
import tempfile
import unittest

from model.PixivListItem import PixivListItem


@unittest.skipUnless(sys.platform == "win32", "UNC paths are Windows-only")
class TestPixivListItemUNC(unittest.TestCase):
    def test_parseList_keeps_unc_paths(self):
        root = r"\\server\share\pix\DOWNLOAD"
        with tempfile.TemporaryDirectory() as tmp:
            lst = os.path.join(tmp, "list.txt")
            with open(lst, "w", encoding="utf-8") as f:
                f.write("123 \\\\server\\share\\pix\\Artist A\n"
                        "456 E:\\dl\\\\Artist B\n"
                        "789 %root%\\Artist C\n")
            paths = [m.path for m in PixivListItem.parseList(lst, root)]
        self.assertEqual(paths, [r"\\server\share\pix\Artist A",
                                 r"E:\dl\Artist B",
                                 r"\\server\share\pix\DOWNLOAD\Artist C"])


if __name__ == "__main__":
    unittest.main()
