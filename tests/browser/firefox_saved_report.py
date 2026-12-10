"""Exercise the offline file index with a real Firefox browser."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.test_scripts import SCRIPTS, beat


class SavedReportInFirefox(unittest.TestCase):
    def test_enter_opens_the_selected_folded_finding_offline(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "beats").mkdir()
        (root / "session.json").write_text("{}", encoding="utf-8")
        for n, path in enumerate(("z.py:3", "a.py:7"), 1):
            (root / "beats" / f"{n}.json").write_text(
                json.dumps(beat(n=n, where=path)), encoding="utf-8"
            )
        subprocess.run(
            [sys.executable, SCRIPTS / "render-report.py", root, "--standalone"], check=True
        )

        playwright = self.enterContext(sync_playwright())
        browser = self.enterContext(playwright.firefox.launch())
        for width in (390, 1280):
            with self.subTest(width=width), browser.new_page(
                java_script_enabled=False, offline=True, viewport={"width": width, "height": 844}
            ) as page:
                requests = []
                page.on("request", lambda request: requests.append(request.url))
                page.goto((root / "report.html").as_uri())
                target = page.locator("#evidence-2")
                expect(target).to_be_hidden()

                page.locator("#index-toggle").press("Enter")
                page.get_by_role("link", name="a.py:7").press("Enter")

                expect(target).to_be_visible()
                expect(page.locator("#item-2[open]")).to_have_count(1)
                expect(page.locator("#evidence-1")).to_be_hidden()
                self.assertEqual(urlsplit(page.url).fragment, "evidence-2")
                external = [url for url in requests if urlsplit(url).scheme in ("http", "https")]
                self.assertEqual(external, [])
