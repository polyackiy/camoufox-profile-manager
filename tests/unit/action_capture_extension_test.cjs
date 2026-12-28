const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '../../src/camoufox_pm/core/action_capture_extension');
async function main() {
const documentId = '07'.repeat(16);
const event = () => ({listeners: [], addListener(fn) { this.listeners.push(fn); }});
let nativeMessages = [], stopped = false, sent = [];
const native = {onDisconnect:event(),onMessage:event(),postMessage(v){nativeMessages.push(v)},disconnect(){stopped=true}};
const browser = {runtime:{id:'addon',connectNative(){return native},onConnect:event()},tabs:{onRemoved:event(),onCreated:event(),onActivated:event(),onUpdated:event()}};
const makePort = (sender,out) => ({sender,onMessage:event(),onDisconnect:event(),postMessage(v){out.push(v)},disconnect(){this.closed=true}});
vm.runInNewContext(fs.readFileSync(path.join(root,'background.js'),'utf8'),{CPM_CAPTURE_CONFIG:{host:'host',generation:'g',origin:'https://site.test'},browser,URL});
const connect=browser.runtime.onConnect.listeners[0];
const sender={id:'addon',frameId:0,url:'https://site.test/?private',tab:{id:8,active:true}};
const port = makePort(sender,sent);
connect(port);
const receive=port.onMessage.listeners[0];
receive({kind:'ready',document:documentId,width:900,height:700},sender);
assert.equal(nativeMessages.length,1);
native.onMessage.listeners[0]({arm:true});
const inputMessage = {kind:'click',generation:'g',document:documentId,width:900,height:700,x:10,y:20};
receive(inputMessage,sender);
assert.equal(nativeMessages.length,1,'Input must wait for the tab to confirm arm');
receive({kind:'armed',generation:'g',document:documentId});
assert.equal(nativeMessages.length,2);
assert.equal(nativeMessages[1].kind,'armed');
assert.equal(nativeMessages[1].tab,8);
assert.equal(nativeMessages[1].generation,'g');
native.onMessage.listeners[0]({accepted:true});
receive(inputMessage,sender);
assert.equal(nativeMessages.length,3);
native.onMessage.listeners[0]({accepted:true});
assert.equal(stopped,false,'Acknowledgement must not disconnect the capture stream');
receive({kind:'scroll',generation:'g',document:documentId,width:900,height:700,x:10,y:20,delta_x:0,delta_y:100},sender);
assert.equal(nativeMessages.length,4);
assert.equal(nativeMessages[3].sequence,2);
assert.equal(nativeMessages[3].document,undefined);
assert.equal(sent[0].document,documentId);
assert.equal(nativeMessages[3].origin,'https://site.test');
assert.equal(JSON.stringify(nativeMessages).includes('private'),false);
for(const other of [{...sender,id:'different'},{...sender,frameId:3}]) {
 const rejected=makePort(other,[]);
 connect(rejected);
 assert.equal(rejected.closed,true);
 assert.equal(rejected.onMessage.listeners.length,0);
}
assert.equal(nativeMessages.length,4);
browser.tabs.onUpdated.listeners[0](8,{url:'https://other.test'});
assert.equal(stopped,true);
assert.equal(port.closed,true);
receive({kind:'click',generation:'g'},sender);
assert.equal(nativeMessages.length,4);
// A disconnect, a second document or a stale acknowledgement ends the
// generation. A fresh port cannot take over an already reviewed binding.
for (const mode of ['disconnect', 'replace', 'stale']) {
  const localNative = makePort(null, []);
  const runtime = {id:'addon', onConnect:event(), connectNative:()=>localNative};
  vm.runInNewContext(fs.readFileSync(path.join(root,'background.js'),'utf8'),{
    CPM_CAPTURE_CONFIG:{host:'host',generation:'g',origin:'https://site.test'},
    browser:{runtime,tabs:browser.tabs},URL,
  });
  const first=makePort(sender,[]);
  runtime.onConnect.listeners[0](first);
  first.onMessage.listeners[0]({kind:'ready',document:documentId,width:900,height:700});
  localNative.onMessage.listeners[0]({arm:true});
  if (mode === 'disconnect') first.onDisconnect.listeners[0]();
  if (mode === 'replace') runtime.onConnect.listeners[0](makePort(sender,[]));
  if (mode === 'stale') first.onMessage.listeners[0]({kind:'armed',generation:'old',document:documentId});
  assert.equal(first.closed,true);
  assert.equal(localNative.closed,true);
  const retry=makePort(sender,[]);
  runtime.onConnect.listeners[0](retry);
  assert.equal(retry.closed,true);
}
console.log('background acknowledgement, origin, sender/frame and stop contracts passed');

// Opaque shadow hosts can hide editable descendants from composedPath().
const shadowRoots = new WeakMap(), listeners = new Map(), contentMessages = [];
class Element { get openOrClosedShadowRoot() {return shadowRoots.get(this)||null;} constructor(tag='div') { this.tag=tag; this.localName=tag; this.isContentEditable=false; this.clientWidth=0; this.clientHeight=0; this.scrollWidth=0; this.scrollHeight=0; } matches(){return ['input','textarea','iframe'].includes(this.tag)} }
class HTMLLabelElement extends Element {}
class HTMLButtonElement extends Element {}
const scroller = new Element('section');
Object.assign(scroller, {clientWidth:300,clientHeight:150,scrollWidth:300,scrollHeight:900,
  scrollLeft:0,scrollTop:0,isConnected:true,
  getBoundingClientRect(){return {left:0,top:0,width:300,height:150}}});
let hit, pending, clock = 0;
const doc={elementFromPoint(){return hit}, scrollingElement:null,addEventListener(type,fn){listeners.set(type,fn)},removeEventListener(type){listeners.delete(type)}};
const location = {protocol:'https:',hostname:'localhost'};
const win={}; win.top=win;
const pagePort=makePort(null,contentMessages);
const contentBrowser={runtime:{connect:()=>pagePort}};
const helpers = fs.existsSync(path.join(root, 'wheel.js'))
  ? fs.readFileSync(path.join(root, 'wheel.js'), 'utf8') : '';
const content = fs.readFileSync(path.join(root, 'content.js'), 'utf8');
vm.runInNewContext(helpers + '\n' + content, {
  browser:contentBrowser,location,document:doc,window:win,crypto:{getRandomValues:(bytes)=>bytes.fill(7)},
  innerWidth:900,innerHeight:700,Element,HTMLElement:Element,HTMLLabelElement,HTMLButtonElement,addEventListener(){},
  performance:{now(){return clock}},
  setTimeout(fn){pending=fn; return 1},clearTimeout(){pending=undefined},
  getComputedStyle(node){return {overflowX:node.overflowX || 'auto',overflowY:'auto',direction:'ltr',
    scrollSnapType:'none',writingMode:'horizontal-tb'}},
});
pagePort.onMessage.listeners[0]({kind:'arm',generation:'g',document:documentId});
const opaque=new Element(); shadowRoots.set(opaque, {mode:'closed'});
const input=new Element('input'), normal=new Element('button');
const click=(target, trusted=true)=>({isTrusted:trusted,button:0,detail:1,clientX:10,clientY:20,composedPath(){return [target]}});
const baseline=contentMessages.length;
listeners.get('click')(click(opaque));
listeners.get('click')(click(input));
listeners.get('click')(click(normal,false));
assert.equal(contentMessages.length,baseline,'Sensitive/closed-shadow/synthetic input must not be captured');
listeners.get('click')(click(normal));
assert.equal(contentMessages.length,baseline+1);
hit = normal;
normal.parentElement = scroller;
const wheel = {
  ...click(normal),deltaMode:1,deltaX:0,deltaY:3,
  composedPath(){return [normal, scroller]},
};
const scroll = () => listeners.get('scroll')({isTrusted:true,target:scroller});
listeners.get('wheel')(wheel);
assert.equal(contentMessages.length,baseline+1,'Wheel input without movement must not dispatch');
scroller.scrollTop = 34;
scroll();
scroller.scrollTop = 57;
scroll();
pending();
const measured = contentMessages.at(-1);
assert.equal(measured.kind,'scroll');
assert.equal(measured.delta_mode,1);
assert.equal(measured.delta_y,3);
assert.equal(measured.scroll_before[1],0);
assert.equal(measured.scroll_after[1],57);
assert.equal(measured.scroll_size[1],150);
const wheelCount = contentMessages.length;
listeners.get('wheel')({...wheel,deltaMode:2});
listeners.get('wheel')({...wheel,deltaY:61});
listeners.get('wheel')({...wheel,isTrusted:false,deltaMode:0,deltaY:7.5});
clock = 1000;
scroller.scrollTop = 70;
scroll();
assert.equal(pending,undefined,'Unrelated movement after expiry must not dispatch');
assert.equal(contentMessages.length,wheelCount);
listeners.get('wheel')({...wheel,deltaMode:0,deltaY:7.5});
scroller.scrollTop = 77.5;
scroll();
pending();
assert.equal(contentMessages.at(-1).delta_y,7.5);
assert.equal(contentMessages.at(-1).scroll_after[1],77.5);
const diagonal = {...wheel,deltaMode:0,deltaX:0.25,deltaY:7.5};
listeners.get('wheel')(diagonal);
scroller.scrollTop = 85;
scroll();
assert.equal(typeof pending, 'function', 'A minor horizontal component must not discard real vertical movement');
pending();
assert.equal(contentMessages.at(-1).delta_x, 0.25, 'Keep the original wheel input units');
assert.equal(contentMessages.at(-1).scroll_after[0], 0, 'Only measured movement is replayed');
assert.equal(contentMessages.at(-1).scroll_after[1], 85);
const originalCount = contentMessages.length;
const nextRow = new Element('em');
nextRow.parentElement = scroller;
hit = nextRow;
listeners.get('wheel')(diagonal);
scroller.scrollTop = 90;
scroll();
assert.equal(typeof pending, 'function', 'A wheel transaction can keep its original child after the list moves');
pending();
assert.equal(contentMessages.length, originalCount + 1);
assert.equal(contentMessages.at(-1).scroll_before[1], 85);
assert.equal(contentMessages.at(-1).scroll_after[1], 90);
for (const horizontal of [-0.25, 0]) {
  listeners.get('wheel')({...diagonal,deltaX:horizontal});
  scroller.scrollTop++;
  scroll();
  assert.equal(typeof pending, 'function', 'Noise on a non-scrollable axis must not break vertical continuity');
  pending();
  assert.equal(contentMessages.at(-1).scroll_after[1], scroller.scrollTop);
}
const beforeNoise = scroller.scrollTop;
listeners.get('wheel')({...diagonal,deltaY:0});
scroller.scrollTop++;
scroll();
assert.equal(typeof pending, 'function', 'A wheel tick with no available axis must not interrupt pending motion');
pending();
assert.equal(contentMessages.at(-1).scroll_before[1], beforeNoise);
assert.equal(contentMessages.at(-1).scroll_after[1], scroller.scrollTop);
const beforeNewPoint = scroller.scrollTop;
listeners.get('wheel')({...diagonal,clientX:11});
scroller.scrollTop++;
scroll();
assert.equal(typeof pending, 'function', 'A new point must be resolved afresh against the same scroller');
pending();
assert.equal(contentMessages.at(-1).x, 11);
assert.equal(contentMessages.at(-1).scroll_before[1], beforeNewPoint);
const continuingCount = contentMessages.length;
hit = normal;
listeners.get('wheel')(diagonal);
const nestedScroller = new Element('section');
Object.assign(nestedScroller, {clientHeight:100, scrollHeight:500, parentElement:scroller});
normal.parentElement = nestedScroller;
hit = nextRow;
listeners.get('wheel')({...diagonal,composedPath(){return [normal, nestedScroller, scroller]}});
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'Ancestor overlap is not an exact match for a stale source scroller');
assert.equal(contentMessages.length, continuingCount);
normal.parentElement = scroller;
hit = normal;
listeners.get('wheel')(diagonal);
input.parentElement = scroller;
hit = input;
listeners.get('wheel')(diagonal);
hit = nextRow;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'A temporary sensitive hit cannot extend a stale wheel transaction');
assert.equal(contentMessages.length, continuingCount);
hit = normal;
scroller.scrollWidth = 500;
scroller.scrollLeft = 10;
listeners.get('wheel')(diagonal);
hit = nextRow;
listeners.get('wheel')({...diagonal,deltaX:-0.25});
scroller.scrollTop++;
scroller.scrollLeft = 9;
scroll();
assert.equal(typeof pending, 'function', 'A reversal starts a fresh segment with a newly checked origin');
pending();
assert.equal(contentMessages.at(-1).scroll_before[0], 10);
assert.equal(contentMessages.at(-1).scroll_after[0], 9);
assert.equal(contentMessages.at(-1).delta_x, -0.25);
assert.equal(contentMessages.length, continuingCount + 1);
scroller.scrollWidth = 300;
scroller.scrollLeft = 0;
hit = normal;
const completedCount = contentMessages.length;
const outerScroller = new Element('section');
Object.assign(outerScroller, {clientWidth:300, scrollWidth:600});
scroller.parentElement = outerScroller;
listeners.get('wheel')(diagonal);
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'Two distinct scroll regions must stay rejected');
assert.equal(contentMessages.length, completedCount);
scroller.parentElement = null;
scroller.scrollWidth = 500;
scroller.overflowX = 'hidden';
listeners.get('wheel')(diagonal);
scroller.scrollLeft = 1;
scroller.scrollTop++;
scroll();
pending();
assert.equal(contentMessages.length, completedCount, 'An actual move in an unsupported axis must stay rejected');
scroller.scrollWidth = 300;
scroller.scrollLeft = 0;
const cancelledWheel = {...wheel};
listeners.get('wheel')(cancelledWheel);
cancelledWheel.defaultPrevented = true;
scroller.scrollTop++;
scroll();
assert.equal(pending,undefined,'A cancelled wheel must not authorize script-driven movement');
assert.equal(contentMessages.length,completedCount);
listeners.get('wheel')(diagonal);
clock += 440;
listeners.get('wheel')({...diagonal,deltaY:0});
clock += 15;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'A perpendicular tick cannot renew the prior gesture');
assert.equal(contentMessages.length, completedCount);
// The compositor can advance beyond the last scroll callback before
// scrollend. The next packet must begin at the actual final position.
const end = () => listeners.get('scrollend')({isTrusted:true,target:scroller});
listeners.get('wheel')(wheel);
scroller.scrollTop += 5;
scroll();
scroller.scrollTop += 3;
end();
assert.equal(contentMessages.at(-1).scroll_after[1], scroller.scrollTop);
assert.equal(pending, undefined);
const finalPosition = scroller.scrollTop;
listeners.get('wheel')(wheel);
scroller.scrollTop += 5;
scroll();
end();
assert.equal(contentMessages.at(-1).scroll_before[1], finalPosition);
const afterEnd = contentMessages.length;
listeners.get('wheel')(wheel);
scroller.scrollTop += 3;
listeners.get('scrollend')({isTrusted:false,target:scroller});
assert.equal(contentMessages.length, afterEnd);
clock += 500;
end();
assert.equal(contentMessages.length, afterEnd);
// A queued scrollend can arrive after the next wheel but before its first
// movement. It must not consume the next gesture or renew its expiry.
listeners.get('wheel')(wheel);
end();
// Under load the first frame of the new notch can take longer than a
// 40 ms batching interval. Its original 450 ms expiry still applies.
clock += 90;
scroller.scrollTop += 5;
scroll();
end();
assert.equal(contentMessages.length, afterEnd + 1);
assert.equal(contentMessages.at(-1).scroll_after[1], scroller.scrollTop);
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'A completed wheel must not admit subsequent motion');
listeners.get('wheel')(wheel);
clock += 400;
end();
clock += 60;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'A stale end cannot renew the capture window');
// Native trace: wheel B arrives, wheel A advances a final fraction of a
// pixel and ends, then B starts moving on the next animation frame.
listeners.get('wheel')(wheel);
scroller.scrollTop += 5;
scroll();
listeners.get('wheel')(wheel);
clock += 89;
scroller.scrollTop += 0.375;
scroll();
end();
const boundary = scroller.scrollTop;
clock += 17;
scroller.scrollTop += 2;
scroll();
assert.equal(typeof pending, 'function', 'A late end must not discard the second notch');
pending();
assert.equal(contentMessages.at(-1).scroll_before[1], boundary);
assert.equal(contentMessages.at(-1).scroll_after[1], boundary + 2);
end();
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined);
listeners.get('wheel')(wheel);
scroller.scrollTop++;
scroll();
listeners.get('wheel')(wheel);
scroller.scrollTop += 0.25;
end();
const afterOverlap = contentMessages.length;
clock += 41;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'Only the adjacent batch may continue after a late end');
assert.equal(contentMessages.length, afterOverlap);
// Two trusted notches before the first frame can produce two separate
// completions even when the second frame misses the batch interval.
listeners.get('wheel')(wheel);
listeners.get('wheel')(wheel);
scroller.scrollTop += 5;
scroll();
end();
const firstEndpoint = scroller.scrollTop;
clock += 90;
scroller.scrollTop += 5;
scroll();
end();
assert.equal(contentMessages.at(-1).scroll_before[1], firstEndpoint);
assert.equal(contentMessages.at(-1).scroll_after[1], firstEndpoint + 5);
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined);
// A busy compositor can queue more than two notches at the same
// starting position. Each distinct completion consumes one pending notch.
for (let i = 0; i < 3; i++) listeners.get('wheel')(wheel);
for (let i = 0; i < 3; i++) {
  const before = scroller.scrollTop;
  clock += 75;
  scroller.scrollTop += 3;
  scroll();
  end();
  assert.equal(contentMessages.at(-1).scroll_before[1], before);
  assert.equal(contentMessages.at(-1).scroll_after[1], before + 3);
}
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'No fourth movement was authorized');
// A and B arrive together. A moves before C, but its scrollend is still
// pending. The first changed position must not consume both A and B.
listeners.get('wheel')(wheel);
listeners.get('wheel')(wheel);
scroller.scrollTop += 4;
scroll();
listeners.get('wheel')(wheel);
end();
for (let i = 0; i < 2; i++) {
  const offset = scroller.scrollTop;
  clock += 65;
  scroller.scrollTop += 4;
  scroll();
  end();
  assert.equal(contentMessages.at(-1).scroll_before[1], offset);
  assert.equal(contentMessages.at(-1).scroll_after[1], offset + 4);
}
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'The third end must close the last queued notch');
// A sustained burst can advance between ticks and still deliver the
// preceding end more than one batch before the last animation frame.
for (let i = 0; i < 3; i++) {
  clock += 60;
  listeners.get('wheel')(wheel);
  scroller.scrollTop += 3;
  scroll();
}
end();
const burstBoundary = scroller.scrollTop;
clock += 65;
scroller.scrollTop += 2;
scroll();
end();
assert.equal(contentMessages.at(-1).scroll_before[1], burstBoundary);
assert.equal(contentMessages.at(-1).scroll_after[1], burstBoundary + 2);
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'The late final frame ends the burst');
for (let i = 0; i < 3; i++) {
  clock += 60;
  listeners.get('wheel')(wheel);
  scroller.scrollTop++;
  scroll();
}
clock += 50;
end();
clock += 71;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'The end must not restart the burst interval');
// A delayed end from the previous notch can arrive after the next wheel.
// Its timestamp predates the new input, so it cannot complete that input.
listeners.get('wheel')({...wheel, timeStamp:clock});
scroller.scrollTop += 5;
scroll();
clock += 60;
listeners.get('wheel')({...wheel, timeStamp:clock});
scroller.scrollTop += 0.25;
listeners.get('scrollend')({isTrusted:true, target:scroller, timeStamp:clock - 2});
const queuedBoundary = scroller.scrollTop;
clock += 75;
scroller.scrollTop += 2;
scroll();
end();
assert.equal(contentMessages.at(-1).scroll_before[1], queuedBoundary);
assert.equal(contentMessages.at(-1).scroll_after[1], queuedBoundary + 2);
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'A stale end cannot create an extra gesture');

listeners.get('wheel')({...wheel, timeStamp:clock});
scroller.scrollTop++;
scroll();
clock += 60;
listeners.get('wheel')({...wheel, timeStamp:clock});
clock += 200;
scroller.scrollTop++;
listeners.get('scrollend')({isTrusted:true, target:scroller, timeStamp:clock - 202});
clock += 251;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'A stale end must not reset the absolute wheel deadline');

// Multiple layout notifications can describe one completion at the same
// position. Do not spend a pending notch on an unchanged duplicate.
listeners.get('wheel')(wheel);
scroller.scrollTop++;
scroll();
listeners.get('wheel')(wheel);
scroller.scrollTop += 0.5;
end();
const duplicateBoundary = scroller.scrollTop;
clock += 10;
end();
clock += 10;
scroller.scrollTop += 3;
scroll();
end();
assert.equal(contentMessages.at(-1).scroll_before[1], duplicateBoundary);
assert.equal(contentMessages.at(-1).scroll_after[1], duplicateBoundary + 3);

// A zero-motion callback must not re-open the old movement indefinitely.
listeners.get('wheel')(wheel);
scroller.scrollTop++;
scroll();
listeners.get('wheel')(wheel);
scroller.scrollTop += 0.5;
end();
clock += 10;
scroll();
clock += 31;
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'An unchanged notification cannot extend the overlap');
// Generic light-DOM hits may authorize only the document scroller
// on an approved public HTTPS origin. A shadow host remains opaque.
clock += 500;
doc.scrollingElement = scroller;
const generic = Object.assign(new Element('div'), {localName:'div', parentElement:scroller});
hit = generic;
const documentWheel = {...wheel, composedPath(){return [generic, scroller]}};
const documentScroll = () => listeners.get('scroll')({isTrusted:true,target:doc});
const initialMessages = contentMessages.length;
for (const [protocol, hostname] of [['https:', 'localhost'], ['https:', '127.0.0.1'], ['http:', 'www.example.org']]) {
  Object.assign(location, {protocol, hostname});
  listeners.get('wheel')(documentWheel);
  scroller.scrollTop++;
  documentScroll();
  assert.equal(pending, undefined);
}
location.protocol = 'https:';
shadowRoots.set(generic, {mode:'closed'});
listeners.get('wheel')(documentWheel);
scroller.scrollTop++;
documentScroll();
assert.equal(pending, undefined);
shadowRoots.delete(generic);
doc.scrollingElement = null;
listeners.get('wheel')(documentWheel);
scroller.scrollTop++;
scroll();
assert.equal(pending, undefined, 'Generic hits cannot authorize a nested scroller');
assert.equal(contentMessages.length, initialMessages);
doc.scrollingElement = scroller;
for (const tag of ['body', 'main', 'p', 'div']) {
  generic.localName = tag;
  const before = scroller.scrollTop;
  listeners.get('wheel')(documentWheel);
  scroller.scrollTop += 5;
  documentScroll();
  listeners.get('scrollend')({isTrusted:true,target:doc});
  assert.equal(contentMessages.at(-1).scroll_before[1], before);
  assert.equal(contentMessages.at(-1).scroll_after[1], before + 5);
  assert.deepEqual(Array.from(contentMessages.at(-1).scroll_rect), [0,0,900,700]);
}
listeners.get('wheel')(documentWheel);
scroller.scrollTop++;
documentScroll();
shadowRoots.set(generic, {mode:'closed'});
pending();
assert.equal(contentMessages.length, initialMessages + 4, 'Recheck the live hit before dispatch');
pagePort.onDisconnect.listeners[0]();
assert.equal(listeners.size,0,'Stop must detach listeners');
console.log('closed shadow, sensitive/synthetic input and listener cleanup contracts passed');

// A replacement document cannot accept an arm issued for the previously reviewed one.
const replacementListeners = new Map();
const replacementDoc = {addEventListener(type,fn){replacementListeners.set(type,fn)},removeEventListener(type){replacementListeners.delete(type)}};
const newPort=makePort(null,[]);
const replacement = {runtime:{connect:()=>newPort}};
vm.runInNewContext(fs.readFileSync(path.join(root,'content.js'),'utf8'),{browser:replacement,document:replacementDoc,window:win,crypto:{getRandomValues:(bytes)=>bytes.fill(12)},innerWidth:900,innerHeight:700,Element,HTMLLabelElement,addEventListener(){}});
assert.equal(newPort.onMessage.listeners[0]({kind:'arm',generation:'g',document:documentId}),undefined);
assert.equal(replacementListeners.size,0);
assert.equal(newPort.closed,true);

}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
