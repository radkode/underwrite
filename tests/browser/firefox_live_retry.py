"""Exercise an interrupted save with a live walk parked on /await."""

import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import expect, sync_playwright

from tests.test_serve import Served


class LiveRetryInFirefox(Served):
    def setUp(self):
        super().setUp()
        playwright = self.enterContext(sync_playwright())
        browser = self.enterContext(playwright.firefox.launch())
        self.page = self.enterContext(browser.new_page(viewport={"width": 390, "height": 844}))
        self.stage = self.page.locator("#stage")
        self.note = self.stage.locator(".note")
        self.hint = self.stage.locator(".retry-hint")
        self.live = self.page.locator("#live")
        self.attempts = []

    def await_action(self):
        with urllib.request.urlopen(self.url + "/await", timeout=20) as response:
            return json.load(response)

    def interrupt_save(self, failures):
        def intercept(route):
            self.attempts.append(route.request.post_data_json)
            if len(self.attempts) <= failures:
                route.abort()
            else:
                route.continue_()

        self.page.route("**/act", intercept)
        self.action = self.enterContext(ThreadPoolExecutor(1)).submit(self.await_action)
        self.page.goto(self.url)
        expect(self.live).to_contain_text("Waiting for you")
        self.note.fill("Check the fallback")
        self.stage.get_by_role("button", name="Save note").click()
        expect(self.hint).to_contain_text("retry automatically on the next live update")
        self.note.fill("What happens offline?")
        self.stage.get_by_role("button", name="Ask question").click()
        expect(self.hint).to_contain_text("Your new action was not sent")
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(self.session.seq, 0)

    def update(self, text):
        self.assertEqual(self.post("/status", {"phase": "parked", "text": text})[0], 200)

    def assert_recovered(self, attempts):
        expect(self.live).to_contain_text("your note is recorded")
        action = self.action.result(timeout=5)
        self.assertEqual(action["action"], "note")
        self.assertEqual(action["note"], "Check the fallback")
        self.assertEqual(action["id"], self.attempts[0]["id"])
        self.assertEqual(self.attempts, [self.attempts[0]] * attempts)
        self.assertEqual([d["action_id"] for d in self.decisions()], [action["id"]])
        expect(self.note).to_have_value("What happens offline?")
        expect(self.hint).to_have_count(0)

    def test_next_advances_without_sending_or_clearing_the_draft(self):
        action = self.enterContext(ThreadPoolExecutor(1)).submit(self.await_action)
        self.page.goto(self.url)
        expect(self.live).to_contain_text("Waiting for you")
        self.note.fill("Unfinished thought")
        self.stage.get_by_role("button", name="Next item").click()
        expect(self.live).to_contain_text("Next item requested. Waiting for the agent.")
        expect(self.live).to_contain_text("Open item 2 for your draft.")
        sent = action.result(timeout=5)
        self.assertEqual(sent["action"], "next")
        self.assertEqual(sent["note"], "")
        events = self.decisions()
        self.assertEqual([event for event in events if event["action"] != "next"], [])
        self.assertEqual([event["action_id"] for event in events], [sent["id"]])
        self.assertEqual(events[0]["note"], "")
        self.page.get_by_role("link", name="Current item").click()
        expect(self.note).to_be_visible()
        expect(self.note).to_have_value("Unfinished thought")
        self.page.reload()
        expect(self.note).to_have_value("Unfinished thought")

    def test_reload_recovers_without_a_live_update(self):
        self.interrupt_save(1)
        expect(self.hint).to_contain_text("Reload to retry the saved note now")
        self.page.reload()
        self.assert_recovered(2)

    def test_live_update_retries_the_original_save(self):
        self.interrupt_save(1)
        expect(self.hint).to_contain_text("Reload to retry the saved note now")
        self.update("First update")
        self.assert_recovered(2)

    def test_second_failure_offers_reload_and_stops_automatic_retries(self):
        self.interrupt_save(2)
        self.update("First update")
        expect(self.hint).to_contain_text("Still waiting for confirmation")
        expect(self.hint).not_to_contain_text("automatically")
        expect(self.hint).to_contain_text("Reload to retry the saved note now")
        self.update("Second update")
        expect(self.live).to_contain_text("Second update")
        self.assertEqual(len(self.attempts), 2)
        self.page.reload()
        self.assert_recovered(3)

    def test_blocked_storage_never_offers_reload(self):
        self.page.add_init_script("Storage.prototype.setItem = () => { throw new Error('blocked') }")
        self.interrupt_save(2)
        expect(self.hint).to_contain_text("Keep this tab open")
        expect(self.hint).not_to_contain_text("Reload")
        self.update("First update")
        expect(self.hint).to_contain_text("Still waiting for confirmation")
        expect(self.hint).to_contain_text("Keep this tab open")
        expect(self.hint).not_to_contain_text("Reload")
        self.note.fill("Check the fallback")
        self.stage.get_by_role("button", name="Save note").click()
        expect(self.live).to_contain_text("your note is recorded")
        self.assertEqual(self.action.result(timeout=5)["id"], self.attempts[0]["id"])
        self.assertEqual(len(self.decisions()), 1)
