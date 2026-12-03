"""Browser end-to-end check of the React UI (Playwright, headless Chromium).

Usage: python scripts/ui_smoke.py [base_url] [screenshot_dir]
Default base_url http://127.0.0.1:8080 (the compose `ui` service).

Covers: demo sign-in, a certified answer, a diagnostic follow-up with chart, an out-of-scope
refusal, evidence panel, report creation, and second-person approval by a different user.
"""

import os
import sys

from playwright.sync_api import expect, sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"
SHOTS = sys.argv[2] if len(sys.argv) > 2 else None
T = 45_000


def shot(page, name):
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)


def ask(page, q):
    page.fill("input[aria-label='Your question']", q)
    page.keyboard.press("Enter")


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1100, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        page.goto(BASE)
        page.get_by_text("West regional manager").click()
        page.get_by_text("What was card revenue in California for Q3 2026?").click()
        expect(page.locator(".answer").first).to_contain_text("$17.6M", timeout=T)
        expect(page.locator(".badge").first).to_have_text("Certified metric")
        print("PASS certified answer in the UI")

        ask(page, "Why did it drop?")
        expect(page.locator(".answer").nth(1)).to_contain_text("Measured contributors", timeout=T)
        expect(page.locator(".answer").nth(1).locator("svg.chart")).to_be_visible()
        print("PASS diagnostic follow-up with chart")

        ask(page, "What was card revenue in Texas for Q3 2026?")
        expect(page.locator(".banner.warn").last).to_contain_text("not authorized", timeout=T)
        print("PASS out-of-scope state refused in the UI")

        page.get_by_text("Evidence").first.click()
        expect(page.locator(".evidence").first).to_contain_text("v2026q3_1")
        page.get_by_text("Add to report").first.click()
        page.get_by_role("button", name="Create report", exact=True).click()
        expect(page.get_by_text("needs approval")).to_be_visible(timeout=T)
        shot(page, "chat")
        print("PASS evidence and report request")

        page.get_by_text("Sign out").click()
        page.get_by_text("Chief Financial Officer").click()
        page.get_by_role("button", name="Reports", exact=True).click()
        page.get_by_text("Waiting for your review").first.click()
        expect(page.locator("iframe")).to_be_visible(timeout=T)
        page.get_by_role("button", name="Approve", exact=True).click()
        expect(page.locator(".state-approved").first).to_be_visible(timeout=T)
        shot(page, "approved")
        print("PASS second-person approval")

        # clarification buttons and removable context chips (CFO's chat tab)
        page.get_by_role("button", name="Chat", exact=True).click()
        ask(page, "Card revenue in California for Q3 2026")
        expect(page.locator(".answer").last).to_contain_text("$17.6M", timeout=T)
        ask(page, "Include Texas")
        page.locator(".clarify .options button", has_text="side by side").click(timeout=T)
        expect(page.locator(".answer").last).to_contain_text("TX", timeout=T)
        print("PASS clarification answered with a button")
        page.get_by_role("button", name="Remove CA, TX").click()
        expect(page.locator(".answer").last).to_contain_text("All authorized data", timeout=T)
        print("PASS context chip removed")

        # regression: slow version refresh must not let a follow-up go out with a stale
        # conversation_version (409). Delay that GET in the browser and ask immediately.
        slow = browser.new_page()
        slow.add_init_script("""
          const f = window.fetch.bind(window);
          window.fetch = async (u, i) => {
            if (/\\/v1\\/conversations\\/[^/]+$/.test(String(u)) && (!i || !i.method || i.method === "GET"))
              await new Promise(r => setTimeout(r, 2500));
            return f(u, i);
          };""")
        slow.goto(BASE)
        slow.get_by_text("Chief Financial Officer").click()
        ask(slow, "Card revenue in California for Q3 2026")
        expect(slow.locator(".answer").last).to_contain_text("$17.6M", timeout=T)
        ask(slow, "Include Texas")
        expect(slow.locator(".clarify .options button", has_text="side by side")).to_be_visible(timeout=T)
        print("PASS follow-up on a slow network (no stale-version conflict)")

        assert not errors, f"page errors: {errors}"
        browser.close()
    print("ui smoke: all checks passed")


if __name__ == "__main__":
    main()
