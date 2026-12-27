"""Offline keyboard and localization acceptance. Run after npm ci in web/."""

import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    with tempfile.TemporaryDirectory() as folder, sync_playwright() as pw:
        path = Path(folder) / "panel.html"
        subprocess.run(
            ["node", "tests/build-reviewed-action-demo.mjs", str(path)],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
        )
        browser = pw.chromium.launch()
        page = browser.new_page(locale="en", offline=True)
        page.set_default_timeout(3000)
        page.goto(path.as_uri())
        panel = page.get_by_role("region")
        check = panel.get_by_role("checkbox")
        status = panel.get_by_role("status")
        fixture = page.get_by_label("Fixture")
        start = panel.get_by_role("button", name="Start")
        stop = panel.get_by_role("button", name="Stop")
        expect(start).to_be_disabled()
        check.check()
        page.get_by_role("button", name="New review").click()
        expect(check).not_to_be_checked()
        expect(start).to_be_disabled()
        fixture.select_option("stale")
        expect(panel.get_by_role("alert")).to_contain_text("Session or tab details changed")
        expect(start).to_have_count(0)
        fixture.select_option("mismatch")
        expect(panel.get_by_role("alert")).to_contain_text("Review blocked")
        expect(start).to_have_count(0)
        expect(stop).to_be_enabled()
        fixture.select_option("normal")
        check.focus()
        page.keyboard.press("Space")
        page.keyboard.press("Tab")
        expect(start).to_be_focused()
        page.keyboard.press("Enter")
        expect(stop).to_be_focused()
        expect(status).to_have_text("Running")
        expect(panel).to_contain_text("In progress: 5")
        page.keyboard.press("Shift+Tab")
        expect(panel.get_by_role("button", name="Pause")).to_be_focused()
        page.keyboard.press("Space")
        expect(status).to_be_focused()
        expect(status).to_have_text("Waiting for pending actions")
        expect(status).to_have_text("Stopped")
        expect(start).to_have_count(0)
        fixture.select_option("partial")
        check.check()
        start.click()
        stop.press("Enter")
        expect(status).to_have_text("Stopped")
        expect(panel.get_by_role("alert")).to_contain_text("different actions")
        expect(panel.get_by_role("alert")).to_contain_text("unknown")
        expect(panel.get_by_text("Outcome unknown")).to_have_count(1)
        page.set_viewport_size({"width": 360, "height": 800})
        for locale, text in [("ru", "Результат неизвестен"), ("zh-CN", "结果未知")]:
            page.get_by_role("combobox").first.select_option(locale)
            expect(panel.get_by_text(text, exact=True)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


if __name__ == "__main__":
    main()
