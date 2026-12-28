/* Only this privileged background talks to native messaging. No external listener. */
const config = CPM_CAPTURE_CONFIG;
let native = null, page = null;
let bound = null, documentId = null, sequence = 0, stopped = false, arming = false, armed = false;
function stop() {
  if (stopped) return;
  stopped = true;
  if (native) native.disconnect();
  if (page) page.disconnect();
}
function connect() {
  native = browser.runtime.connectNative(config.host);
  native.onDisconnect.addListener(stop);
  native.onMessage.addListener((message) => {
    if (stopped) return;
    if (message.accepted === true && armed) return;
    if (message.arm === true && !arming && !armed) {
      arming = true;
      try {
        page.postMessage({kind: 'arm', generation: config.generation, document: documentId});
      } catch { stop(); }
    } else stop();
  });
}
// A single port preserves order and binds every packet, including the arm
// acknowledgement, to the exact content script that announced this document.
browser.runtime.onConnect.addListener((port) => {
  const sender = port.sender;
  if (stopped || sender?.id !== browser.runtime.id || !sender.tab || sender.frameId !== 0) {
    port.disconnect();
    return;
  }
  let origin;
  try { origin = new URL(sender.url).origin; } catch { port.disconnect(); stop(); return; }
  if (page || origin !== config.origin || !sender.tab.active) {
    port.disconnect();
    stop();
    return;
  }
  page = port;
  bound = sender.tab.id;
  port.onDisconnect.addListener(stop);
  port.onMessage.addListener((value) => {
    if (stopped) return;
    try {
      if (value.kind === 'ready' && documentId === null &&
          typeof value.document === 'string' && /^[0-9a-f]{32}$/.test(value.document)) {
        documentId = value.document;
        connect();
        native.postMessage({kind: 'ready', tab: bound, generation: config.generation,
          origin, width: value.width, height: value.height});
      } else if (!documentId || value.document !== documentId || value.generation !== config.generation) {
        stop();
      } else if (value.kind === 'armed' && arming && !armed) {
        arming = false;
        armed = true;
        native.postMessage({kind: 'armed', tab: bound, generation: config.generation});
      } else if (['click', 'scroll'].includes(value.kind)) {
        if (!armed) return;
        const {document: _document, ...input} = value;
        native.postMessage({...input, tab: bound, origin, sequence: ++sequence});
      } else stop();
    } catch { stop(); }
  });
});
browser.tabs.onRemoved.addListener((tab) => { if (tab === bound) stop(); });
browser.tabs.onCreated.addListener(() => { if (bound !== null) stop(); });
browser.tabs.onActivated.addListener(({tabId}) => {
  if (bound !== null && tabId !== bound) stop();
});
browser.tabs.onUpdated.addListener((tab, change) => {
  if (tab === bound && (change.url || change.status === 'loading')) stop();
});
