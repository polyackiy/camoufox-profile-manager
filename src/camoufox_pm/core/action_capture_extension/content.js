/* Developer capture gate. No page bridge, DOM selectors, text or stored state. */
(() => {
  if (window.top !== window) return;
  // The nonce resides only in this content script's isolated document realm.
  const documentId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (value) => value.toString(16).padStart(2, '0')).join('');
  const WHEEL_WINDOW_MS = 450;
  const WHEEL_BATCH_MS = 40;
  const BURST_GAP_MS = 3 * WHEEL_BATCH_MS;
  let generation = null;
  let stopped = false;
  let wheel = null, wheelTimer = null;

  const sensitive = (node) => node instanceof Element && (
    // Extension-only API also sees closed roots; do not inspect their values.
    node.openOrClosedShadowRoot !== null ||
    node.matches('input,textarea,select,option,iframe,frame,object,embed,[inert],dialog') ||
    node.isContentEditable || (node instanceof HTMLLabelElement && node.control)
  );

  function reviewWheelHit(hit, target) {
    if (!(hit instanceof HTMLElement)) return false;
    const external = location.protocol === 'https:' &&
      !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
    // The isolated extension can inspect even a closed shadow root. For
    // ordinary HTTPS pages, the privileged follower may move the document
    // directly without delivering input to this generic element.
    const documentScroll = external && target && target === document.scrollingElement;
    if (!documentScroll && !wheelHitCanBeReviewed(hit)) return false;
    for (let node = hit; node; node = node.parentElement) {
      if (sensitive(node)) return false;
      if (!external) continue;
      if (node.localName.includes('-') || node.assignedSlot || node.matches(
          'label,:disabled,a[download],area[download],[role~="textbox"],[role~="searchbox"],' +
          '[role~="combobox"],[role~="spinbutton"],[role~="listbox"],[role~="slider"]'
      ) || (node instanceof HTMLButtonElement && node.form && node.type !== 'button')) return false;
    }
    return true;
  }

  function capturePoint(event, path) {
    if (!generation || stopped || !event.isTrusted || event.ctrlKey || event.altKey ||
        event.metaKey || event.shiftKey || path.some(sensitive)) return null;
    const x = Math.floor(event.clientX), y = Math.floor(event.clientY);
    if (!Number.isInteger(x) || !Number.isInteger(y) ||
        x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return null;
    return {generation, document: documentId, width: innerWidth, height: innerHeight, x, y};
  }

  const port = browser.runtime.connect();
  function send(value) {
    if (stopped) return;
    try { port.postMessage(value); } catch { stop(); }
  }

  function cancelTimer() {
    if (wheelTimer !== null) clearTimeout(wheelTimer);
    wheelTimer = null;
  }

  function flushWheel() {
    cancelTimer();
    if (!wheel?.observed) return;
    if (performance.now() >= wheel.until || wheel.point.width !== innerWidth ||
        wheel.point.height !== innerHeight || !wheel.target.isConnected || wheel.event.defaultPrevented) {
      wheel = null;
      return;
    }
    const {deltaX, deltaY, mode, size, rect, before, observed, target, point} = wheel;
    const hit = document.elementFromPoint(point.x, point.y);
    const valid = reviewWheelHit(hit, target) &&
      wheelRegion(hit, deltaX, deltaY) === target &&
      wheelSize(target).every((dimension, axis) => dimension === size[axis]) &&
      wheelRect(target).every((dimension, axis) => dimension === rect[axis]);
    if (!valid) {
      wheel = null;
      return;
    }
    wheel.observed = null;
    const movedX = observed[0] - before[0], movedY = observed[1] - before[1];
    if (!movedX && !movedY) return;
    // Input can include noise on an absent axis. Every axis that actually
    // moved still has to resolve to this same reviewed region.
    if (wheelTarget(hit, movedX, movedY) !== target) {
      wheel = null;
      return;
    }
    wheel.before = observed;
    send({
      ...point, kind: 'scroll', delta_x: deltaX, delta_y: deltaY, delta_mode: mode,
      scroll_size: size, scroll_rect: rect, scroll_before: before, scroll_after: observed,
    });
  }

  function wheelRegion(hit, x, y) {
    return wheelTarget(hit, x, y, {allowMissingAxis: true});
  }

  function onWheel(event) {
    const path = event.composedPath();
    const point = capturePoint(event, path);
    if (!point) return;
    // Access the unit before reading the deltas. Firefox may otherwise give
    // older consumers different units for compatibility.
    const mode = event.deltaMode;
    const deltaX = event.deltaX, deltaY = event.deltaY;
    const limit = mode === 0 ? 2000 : 60;
    if (![0, 1].includes(mode) || ![deltaX, deltaY].every(Number.isFinite) ||
        Math.abs(deltaX) > limit || Math.abs(deltaY) > limit ||
        (!deltaX && !deltaY)) return;
    const hit = document.elementFromPoint(point.x, point.y);
    const region = wheelRegion(hit, deltaX, deltaY);
    const eligibleHit = reviewWheelHit(hit, region || wheel?.target);
    const target = eligibleHit ? region : null;
    // Gecko can keep a wheel transaction's old child after the list moves or
    // the wheel reverses. Independently resolve both hits to the same scroller.
    const eventHit = path.find(node => node instanceof HTMLElement);
    const eventTarget = eventHit === hit ? target : wheelRegion(eventHit, deltaX, deltaY);
    const now = performance.now();
    const samePoint = wheel && !wheel.event.defaultPrevented && wheel.until > now &&
      (wheel.resumeUntil === null || now < wheel.resumeUntil) &&
      wheel.point.x === point.x && wheel.point.y === point.y &&
      wheel.point.width === point.width && wheel.point.height === point.height;
    // A perpendicular tick with nowhere to scroll must not cancel an already
    // measured gesture. It does not extend that gesture's authority or time.
    if (!target && !eventTarget && eligibleHit && samePoint && wheel.mode === mode &&
        !(deltaX && wheelTarget(hit, deltaX, 0)) && !(deltaY && wheelTarget(hit, 0, deltaY)) &&
        path.includes(wheel.target) && wheelRegion(hit, wheel.deltaX, wheel.deltaY) === wheel.target &&
        wheelRegion(eventHit, wheel.deltaX, wheel.deltaY) === wheel.target) return;
    if (!target || eventTarget !== target || !path.includes(target)) {
      flushWheel();
      wheel = null;
      return;
    }
    const continuing = samePoint && wheel.target === target && wheel.mode === mode &&
      (Math.sign(wheel.deltaX) === Math.sign(deltaX) || wheelTarget(hit, 1, 0) === null) &&
      (Math.sign(wheel.deltaY) === Math.sign(deltaY) || wheelTarget(hit, 0, 1) === null);
    if (continuing) {
      wheel.ticks = now - wheel.lastTick <= BURST_GAP_MS ? Math.min(3, wheel.ticks + 1) : 1;
      wheel.lastTick = now;
      wheel.event = event;
      const current = wheelPosition(target);
      // Once multiple ticks have queued before a frame, a changed position
      // alone cannot drain them. Only distinct trusted ends consume the queue.
      const awaitingFrame = wheel.pendingFrames > 0 ||
        current.every((v, i) => v === wheel.tickStart[i]) ||
        (wheel.resumeUntil === null && wheel.endedAt?.every((v, i) => v === current[i]));
      wheel.pendingFrames = awaitingFrame ? Math.min(7, wheel.pendingFrames + 1) : 0;
      wheel.endedAt = null;
      wheel.tickStart = current;
      wheel.overlapping = true;
      wheel.resumeUntil = null;
      wheel.deltaX = deltaX;
      wheel.deltaY = deltaY;
      wheel.until = now + WHEEL_WINDOW_MS;
      return;
    }
    flushWheel();
    const tickStart = wheelPosition(target);
    wheel = {
      point, event, deltaX, deltaY, mode, target, size: wheelSize(target), rect: wheelRect(target),
      tickStart, endedAt: null, before: tickStart, observed: null, until: now + WHEEL_WINDOW_MS,
      ticks: 1, lastTick: now, overlapping: false, pendingFrames: 0, resumeUntil: null,
    };
  }

  function onScroll(event) {
    if (!wheel || wheel.event.defaultPrevented || !event.isTrusted ||
        event.target !== (wheel.target === document.scrollingElement ? document : wheel.target) ||
        performance.now() >= wheel.until) return;
    if (wheel.resumeUntil !== null && performance.now() >= wheel.resumeUntil) {
      wheel = null;
      return;
    }
    const position = wheelPosition(wheel.target);
    // A repeated notification at the last endpoint is not movement and
    // must not clear the deadline for a late animation frame.
    if (!wheel.observed && position.every((offset, axis) => offset === wheel.before[axis])) return;
    if (position.some((offset, axis) => {
      const delta = offset - wheel.before[axis];
      const input = axis === 0 ? wheel.deltaX : wheel.deltaY;
      return delta && Math.sign(delta) !== Math.sign(input);
    })) return;
    wheel.resumeUntil = null;
    wheel.endedAt = null;
    wheel.observed = position;
    if (wheelTimer === null) wheelTimer = setTimeout(flushWheel, WHEEL_BATCH_MS);
  }

  function finishWheel(event) {
    if (!event.isTrusted) return;
    flushWheel();
    wheel = null;
  }

  function onScrollEnd(event) {
    if (wheel && event.target === (wheel.target === document.scrollingElement ? document : wheel.target)) {
      if (!event.isTrusted) return;
      // Gecko may deliver the final subpixel motion and scrollend of the
      // previous notch just after the next trusted wheel. Flush that endpoint
      // and limit a moving overlap to one batch. If the new notch has
      // not moved at all, its first frame can still arrive until the
      // original wheel deadline. A scrollend never renews that deadline.
      const now = performance.now();
      const overlapping = wheel.overlapping;
      const position = wheelPosition(wheel.target);
      if (wheel.endedAt && position.every((v, i) => v === wheel.endedAt[i])) return;
      const unmoved = position.every((v, i) => v === wheel.tickStart[i]);
      // Both trusted events come from this document. The callback order
      // may differ from the compositor's event order on a busy main thread.
      const priorEnd = overlapping && event.timeStamp > 0 && event.timeStamp < wheel.event.timeStamp;
      onScroll(event);
      flushWheel();
      if (wheel && !wheel.event.defaultPrevented && now < wheel.until && (overlapping || unmoved)) {
        // Each separate completion consumes at most one queued notch.
        // Never extend the deadline on a scroll or scrollend.
        // For a sustained burst, a previous end can precede the next
        // frame by more than one batch. Bound the extra interval from
        // the last trusted tick, never from a later scroll callback.
        const adjacent = now + WHEEL_BATCH_MS;
        const resume = wheel.ticks >= 3 ? Math.max(adjacent, wheel.lastTick + BURST_GAP_MS) : adjacent;
        wheel.endedAt = position;
        wheel.resumeUntil = unmoved || priorEnd || wheel.pendingFrames > 0 ? null : resume;
        wheel.ticks = 1;
        wheel.pendingFrames = Math.max(0, wheel.pendingFrames - 1);
        wheel.overlapping = wheel.pendingFrames > 0;
      } else {
        wheel = null;
      }
    }
  }

  function click(event) {
    const point = capturePoint(event, event.composedPath());
    if (!point || event.button !== 0 || event.detail !== 1) return;
    flushWheel();
    wheel = null;
    send({...point, kind: 'click'});
  }

  function stop() {
    if (stopped) return;
    stopped = true;
    generation = null;
    cancelTimer();
    wheel = null;
    document.removeEventListener('click', click, true);
    document.removeEventListener('wheel', onWheel, true);
    document.removeEventListener('scroll', onScroll, true);
    document.removeEventListener('scrollend', onScrollEnd, true);
    document.removeEventListener('pointerdown', finishWheel, true);
    document.removeEventListener('keydown', finishWheel, true);
    port.disconnect();
  }
  port.onDisconnect.addListener(stop);
  port.onMessage.addListener((message) => {
    if (message.kind === 'arm' && message.document === documentId && !stopped && generation === null) {
      generation = message.generation;
      document.addEventListener('click', click, true);
      // Let the main thread observe the starting position before default
      // scrolling. This observer never prevents the browser's default action.
      document.addEventListener('wheel', onWheel, {capture: true, passive: false});
      document.addEventListener('scroll', onScroll, true);
      document.addEventListener('scrollend', onScrollEnd, true);
      document.addEventListener('pointerdown', finishWheel, true);
      document.addEventListener('keydown', finishWheel, true);
      send({kind: 'armed', document: documentId, generation});
    } else stop();
  });
  addEventListener('pagehide', stop, {once: true});
  send({kind: 'ready', document: documentId, width: innerWidth, height: innerHeight});
})();
