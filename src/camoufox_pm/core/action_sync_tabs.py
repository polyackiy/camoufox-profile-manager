"""Reviewed click and scroll playback without a page-callable bridge.

The Playwright handle pins the document across preflight and dispatch. External
HTTPS requires the managed Camoufox Xray sandbox. Pages control their own DOM.
Playback is a synthetic DOM click without a physical pointer sequence or
trusted user activation.
"""

from __future__ import annotations

from collections.abc import Awaitable
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from playwright.async_api import Error

from .action_sync import Click

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Dialog, JSHandle, Page

    from .action_sync import Action, Scroll, SendAction
    from .browser_session import BrowserSession


# The URL and geometry come from the manager's review. Capture can only supply
# integer coordinates. A single synchronous evaluation guards the hit and clicks
# it within the execution context of the reviewed document's root handle.
_REVIEWED_DOCUMENT = """
    const root = review.root;
    const external = !['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);
    // Defense in depth for the pinned managed browser. Reject a page-world
    // context, including a non-isolated browser. Never call page functions
    // or dereference members of an unwrapped page object.
    if (external && (location.protocol !== 'https:' ||
        typeof XPCNativeWrapper !== 'function' || document.defaultView === globalThis ||
        document.wrappedJSObject === document ||
        XPCNativeWrapper(document.wrappedJSObject) !== document ||
        XPCNativeWrapper(window.wrappedJSObject) !== document.defaultView)) return false;
    if (window !== window.top || !root || document.documentElement !== root || !root.isConnected ||
        (location.protocol !== 'http:' && location.protocol !== 'https:') ||
        location.href !== url || location.origin !== origin || window.origin !== origin ||
        innerWidth !== width || innerHeight !== height || document.designMode === 'on' ||
        document.querySelector('dialog:modal, [aria-modal="true"]')) {
        return false;
    }
"""

_REVIEWED_HIT = """
    const shadowHost = /^(article|aside|blockquote|body|div|footer|h[1-6]|header|main|nav|p|section|span)$/;
    if (!(hit instanceof HTMLElement) || hit.getRootNode() !== document ||
        (!documentScroll && shadowHost.test(hit.localName))) return false;
    const unsupported = 'input,textarea,select,option,label,iframe,frame,object,embed,' +
        'dialog,:disabled,[inert],a[download],area[download],[role~="textbox"],[role~="searchbox"],' +
        '[role~="combobox"],[role~="spinbutton"],[role~="listbox"],[role~="slider"]';
    for (let node = hit; node; node = node.parentElement) {
        if (node.matches(unsupported) || node.isContentEditable || node.shadowRoot ||
            node.localName.includes('-') || node.assignedSlot ||
            (node instanceof HTMLButtonElement && node.form && node.type !== 'button')) {
            return false;
        }
    }
"""

_CLICK = (
    "(review, {url, origin, width, height, point, dispatch}) => {"
    + """
    if (point === null && (innerWidth !== width || innerHeight !== height)) {
        return 'viewport_mismatch';
    }
"""
    + _REVIEWED_DOCUMENT
    + """
    if (point === null) return true;
    const [x, y] = point;
    if (!Number.isInteger(x) || !Number.isInteger(y) || x < 0 || y < 0 || x >= width || y >= height) {
        return false;
    }
    const hit = document.elementFromPoint(x, y);
    const documentScroll = false;
"""
    + _REVIEWED_HIT
    + """
    const {left, top, width: w, height: h} = hit.getBoundingClientRect();
    const rect = [left, top, w, h];
    const link = hit.closest('a,area');
    if (!dispatch) {
        review.click = {hit, rect, link, href: link?.href, target: link?.target};
        return true;
    }
    const expected = review.click;
    review.click = null;
    if (!expected || expected.hit !== hit || expected.link !== link ||
        expected.href !== link?.href || expected.target !== link?.target ||
        !rect.every((value, i) => value === expected.rect[i])) return false;
    HTMLElement.prototype.click.call(hit);
    return true;
}"""
)

_WHEEL_UTILITIES = (
    Path(__file__)
    .with_name("action_capture_extension")
    .joinpath("wheel.js")
    .read_text(encoding="utf-8")
)
_SCROLL = (
    "(review, {url, origin, width, height, point, before, after, size, rect, expires, target}) => {"
    + _REVIEWED_DOCUMENT
    + _WHEEL_UTILITIES
    + """
    const [x, y] = point;
    const hit = document.elementFromPoint(x, y);
    const scroller = wheelTarget(hit, after[0] - before[0], after[1] - before[1]);
    // The Xray sandbox cannot inspect a closed shadow tree. For a generic
    // host hit, only move the document itself. No input is sent to the host.
    const documentScroll = external && scroller === document.scrollingElement;
"""
    + _REVIEWED_HIT
    + """
    if (scroller === null || (!documentScroll && !wheelHitCanBeReviewed(hit)) ||
        !wheelSize(scroller).every((value, index) => value === size[index]) ||
        !wheelRect(scroller).every((value, index) => value === rect[index])) return false;
    const {left, top, width: hitWidth, height: hitHeight} = hit.getBoundingClientRect();
    const hitRect = [left, top, hitWidth, hitHeight];
    const matches = (position) => wheelPosition(scroller)
        .every((value, index) => Math.abs(value - position[index]) <= 0.5);
    if (!matches(before)) return false;
    if (target === null) return {scroller, hit, hitRect};
    if (target.scroller !== scroller || target.hit !== hit ||
        !hitRect.every((value, index) => value === target.hitRect[index]) ||
        performance.timeOrigin + performance.now() >= expires) return false;
    Element.prototype.scrollTo.call(scroller, {left: after[0], top: after[1], behavior: 'instant'});
    return matches(after);
}"""
)


_PAGE_EVENTS: tuple[
    Literal["close", "crash", "frameattached", "framedetached", "framenavigated"], ...
] = ("close", "crash", "frameattached", "framedetached", "framenavigated")


class ReviewedTabRejected(RuntimeError):
    """Fixed diagnostic without URLs, event content or browser exception text."""

    def __init__(self) -> None:
        super().__init__("Reviewed tab is no longer eligible for action playback")


class ViewportMismatch(ReviewedTabRejected):
    """The selected follower has different content dimensions."""


class ReviewedTab:
    """One manager-selected Page and document. Close after the owning run drains."""

    def __init__(
        self, session: BrowserSession, page: Page, origin: str, width: int, height: int
    ) -> None:
        self._session = session
        self._context: BrowserContext = page.context
        self._page = page
        self._frame = page.main_frame
        self._url = page.url
        self._origin = origin
        self._width = width
        self._height = height
        self._handle: JSHandle | None = None
        self._scroll_target: JSHandle | None = None
        self._click_generation = 0
        self._valid = True
        self._listeners = ExitStack()

    @classmethod
    async def review(
        cls, session: BrowserSession, page: Page, *, origin: str, width: int, height: int
    ) -> ReviewedTab:
        """Pin the selected tab, checking it against the approved origin and viewport."""
        if (
            type(origin) is not str
            or not origin.startswith(("http://", "https://"))
            or type(width) is not int
            or type(height) is not int
            or width <= 0
            or height <= 0
        ):
            raise ReviewedTabRejected()
        if page.viewport_size is not None and page.viewport_size != {
            "width": width,
            "height": height,
        }:
            raise ViewportMismatch()
        reviewed = cls(session, page, origin, width, height)
        if not reviewed._url.startswith(("http://", "https://")) or not reviewed.is_current():
            raise ReviewedTabRejected()
        try:
            reviewed._listen()
            try:
                # Keep the snapshot private to the remote handle. Never put
                # captured state on a DOM node, window or page-visible binding.
                reviewed._handle = await page.evaluate_handle(
                    "() => ({root: document.documentElement, click: null})"
                )
            except Error:
                raise ReviewedTabRejected() from None
            await reviewed._evaluate(None)
            return reviewed
        except BaseException:
            await reviewed.close()
            raise

    def _listen(self) -> None:
        invalidate = self._invalidate
        for event in _PAGE_EVENTS:
            self._page.on(event, invalidate)
            self._listeners.callback(self._page.remove_listener, event, invalidate)
        for context_event in ("page", "close"):
            self._context.on(context_event, invalidate)
            self._listeners.callback(self._context.remove_listener, context_event, invalidate)
        dialog = self._on_dialog
        self._context.on("dialog", dialog)
        self._listeners.callback(self._context.remove_listener, "dialog", dialog)

    def _invalidate(self, _event: object = None) -> None:
        self._valid = False

    def _on_dialog(self, dialog: Dialog) -> Awaitable[None]:
        self._invalidate()
        return self._settle_dialog(dialog)

    @staticmethod
    async def _settle_dialog(dialog: Dialog) -> None:
        # Match Playwright's default handling so subscribing to dialogs does
        # not leave the browser blocked. Never inspect the dialog's content.
        with suppress(Error):
            if dialog.type == "beforeunload":
                await dialog.accept()
            else:
                await dialog.dismiss()

    def is_current(self) -> bool:
        """Check locally observed identity and invalidation, without starting browser I/O."""
        if not self._valid:
            return False
        page = self._page
        viewport = page.viewport_size
        self._valid = (
            self._session.context is self._context
            and page.context is self._context
            and any(member is page for member in self._context.pages)
            and not page.is_closed()
            and page.main_frame is self._frame
            and page.url == self._url
            # Camoufox may use the native window without a configured viewport.
            # The in-document checks always inspect the actual viewport.
            and (viewport is None or viewport == {"width": self._width, "height": self._height})
        )
        return self._valid

    async def _evaluate(self, point: list[int] | None, *, dispatch: bool = False) -> None:
        handle = self._handle
        if handle is None or not self.is_current():
            raise ReviewedTabRejected()
        try:
            accepted = await handle.evaluate(
                _CLICK,
                {
                    "url": self._url,
                    "origin": self._origin,
                    "width": self._width,
                    "height": self._height,
                    "point": point,
                    "dispatch": dispatch,
                },
            )
        except Error:
            self._invalidate()
            raise ReviewedTabRejected() from None
        if point is None and accepted == "viewport_mismatch":
            self._invalidate()
            raise ViewportMismatch()
        if accepted is not True or (not dispatch and not self.is_current()):
            self._invalidate()
            raise ReviewedTabRejected()

    def _check_point(self, action: Action) -> None:
        if (
            type(action.x) is not int
            or type(action.y) is not int
            or not 0 <= action.x < self._width
            or not 0 <= action.y < self._height
        ):
            raise ReviewedTabRejected()

    async def prepare_action(self, action: Action) -> SendAction:
        if isinstance(action, Click):
            return await self.prepare_click(action)
        return await self._prepare_scroll(action)

    async def prepare_click(self, click: Click) -> SendAction:
        """Check a bounded hit, then hand the broker a single-use browser command."""
        self._check_point(click)
        point = [click.x, click.y]
        self._click_generation += 1
        generation = self._click_generation
        await self._evaluate(point)
        spent = False

        async def send() -> None:
            nonlocal spent
            if spent or generation != self._click_generation:
                raise ReviewedTabRejected()
            spent = True
            await self._evaluate(point, dispatch=True)

        return send

    async def _prepare_scroll(self, scroll: Scroll) -> SendAction:
        """Pin the exact scroller and require the approved starting position at delivery."""
        self._check_point(scroll)
        previous, self._scroll_target = self._scroll_target, None
        if previous is not None:
            with suppress(Error):
                await previous.dispose()
        handle = self._handle
        if handle is None or not self.is_current():
            raise ReviewedTabRejected()
        args = {
            "url": self._url,
            "origin": self._origin,
            "width": self._width,
            "height": self._height,
            "point": [scroll.x, scroll.y],
            "before": list(scroll.before),
            "after": list(scroll.after),
            "size": list(scroll.size),
            "rect": list(scroll.rect),
            "expires": scroll.expires_ms,
        }
        try:
            target = await handle.evaluate_handle(_SCROLL, {**args, "target": None})
            self._scroll_target = target
            accepted = await target.evaluate("(snapshot) => snapshot !== false")
        except Error:
            self._invalidate()
            raise ReviewedTabRejected() from None
        if accepted is not True or not self.is_current():
            self._invalidate()
            raise ReviewedTabRejected()
        spent = False

        async def send() -> None:
            nonlocal spent
            if spent or self._scroll_target is not target or not self.is_current():
                raise ReviewedTabRejected()
            spent = True
            try:
                accepted = await handle.evaluate(_SCROLL, {**args, "target": target})
            except Error:
                self._invalidate()
                raise ReviewedTabRejected() from None
            if accepted is not True:
                self._invalidate()
                raise ReviewedTabRejected()

        return send

    async def close(self) -> None:
        """Release only this review's listeners and browser handle."""
        self._invalidate()
        # Removing the last dialog listener sends a subscription update. A
        # scoped recovery can already have closed the SDK connection here.
        with suppress(Error):
            self._listeners.close()
        handles = (self._scroll_target, self._handle)
        self._scroll_target = self._handle = None
        for handle in handles:
            if handle is not None:
                with suppress(Error):
                    await handle.dispose()
