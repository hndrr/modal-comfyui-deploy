import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const editor = await readFile(new URL("../viewer/redline-editor.js", import.meta.url), "utf8");
const script = editor.replace("export function", "function") + await readFile(new URL("../viewer/redline.js", import.meta.url), "utf8");
const video = {prompt_id: "job", index: 0, url: "/clip.mp4", filename: "clip.mp4", etag: '"v1"'};
const key = JSON.stringify([video.prompt_id, video.index, video.url, video.etag]);
const mark = {
  id: "11111111-1111-4111-8111-111111111111", frame: 0, start: 0, end: 0,
  note: "remove sign", shapes: [], image: "data:image/jpeg;base64,/9j/2Q==",
};
const mountedEditors = new WeakMap();

function openWidget(host, fetch, request, sharedDrafts) {
  const element = () => ({
    children: [], listeners: {}, validity: {badInput: false},
    addEventListener(name, fn) { this.listeners[name] = fn; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    querySelector(selector) { return selector === "[name=rl-tool]:checked" ? {value: "pen"} : null; },
    getBoundingClientRect() { return {left: 0, top: 0}; },
    setPointerCapture() {}, focus() {}, pause() {}, before() {}, setAttribute() {},
    classList: {toggle() {}}, getContext: () => ({setTransform() {}, clearRect() {}}),
  });
  const elements = new Map();
  const document = {createElement: element, getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }};
  const player = Object.assign(element(), {currentTime: 0});
  const globals = {
    window: {openai: host}, document, player, initialized: !!request, serverTools: false, request,
    devicePixelRatio: 1, fetch, URL, AbortSignal, crypto, sharedDrafts,
    addEventListener() {}, ResizeObserver: class { observe() {} }, File, atob,
  };
  let render;
  if (sharedDrafts) {
    if (!mountedEditors.has(sharedDrafts))
      mountedEditors.set(sharedDrafts, runInNewContext(editor.replace("export function", "function") + "\nmountReview", globals));
    render = mountedEditors.get(sharedDrafts)(player, id => document.getElementById(id), request, () => false, () => false, undefined, sharedDrafts);
  } else render = runInNewContext(script + "\nreviewResult", globals);
  render(video, {});
  return {render, player, elements, send: elements.get("rl-send"), openShare: elements.get("rl-open"),
    sync: elements.get("rl-sync"), status: elements.get("rl-status")};
}

function sharingHost() {
  return {
    widgetState: {privateContent: {redline: {[key]: {marks: [mark]}}}},
    setWidgetState(state) { this.widgetState = structuredClone(state); },
    async callTool() {
      return {_meta: {"pmd/review": {base: "https://media.example.test/draft", label: video.filename,
        version: video.etag, ref: {prompt_id: video.prompt_id, index: 0}}}};
    },
  };
}

test("a second pointer cannot replace or finish the active stroke", async () => {
  const host = {setWidgetState(state) { this.widgetState = structuredClone(state); }};
  const {elements, player} = openWidget(host);
  Object.assign(player, {videoWidth: 100, videoHeight: 100, readyState: 2});
  const canvas = elements.get("rl-canvas");
  Object.assign(canvas, {clientWidth: 100, clientHeight: 100});
  const pointer = (type, id, coord) => canvas.listeners[type]({pointerId: id, button: 0, clientX: coord, clientY: coord});
  elements.get("rl-draw").onclick();
  pointer("pointerdown", 1, 10);
  pointer("pointerdown", 2, 80);
  pointer("pointermove", 2, 90);
  pointer("pointerup", 2, 90);
  pointer("lostpointercapture", 2, 90);
  pointer("pointermove", 1, 25);
  elements.get("rl-draw").onclick();
  pointer("pointermove", 1, 50);
  pointer("pointerup", 1, 25);
  elements.get("rl-note").value = "keep this stroke";
  player.hidden = true;
  await elements.get("rl-add").onclick();
  assert.deepEqual(host.widgetState.privateContent.redline[key].marks[0].shapes,
    [{kind: "pen", points: [{x: 0.1, y: 0.1}, {x: 0.25, y: 0.25}]}]);
});

test("deleting a mark after a lost save response also deletes the committed remote copy", async () => {
  const host = sharingHost();
  let remote = {revision: 0, marks: []};
  const fetchDraft = async (_url, init) => {
    if (init.method !== "POST") return Response.json(remote);
    remote = {revision: remote.revision + 1, marks: JSON.parse(init.body).marks};
    if (remote.revision === 1) throw Error("response lost");
    return Response.json({revision: remote.revision});
  };
  async function reopen() {
    const widget = openWidget(host, fetchDraft);
    widget.render(video, {"split/review": {sharing: true, version: video.etag}});
    await widget.openShare.onclick();
    return widget;
  }
  const first = await reopen();
  await first.sync.onclick();
  assert.deepEqual(remote.marks.map(m => m.id), [mark.id]);
  const second = await reopen();
  second.elements.get("rl-list").children[0].children[0].children[3].onclick();
  await second.sync.onclick();
  assert.deepEqual(remote, {revision: 2, marks: []});
  assert.deepEqual(host.widgetState.privateContent.redline[key].deleted, []);
});

test("a save that finishes after reopening the editor preserves new marks and deletions", async () => {
  const drafts = new Map();
  const host = sharingHost();
  const started = Promise.withResolvers(), receipt = Promise.withResolvers();
  const existing = Array.from({length: 59}, () => ({...mark, id: crypto.randomUUID()}));
  let remote = {revision: 0, marks: existing};
  const fetchDraft = async (_url, init) => {
    if (init.method !== "POST") return Response.json(remote);
    remote = {revision: remote.revision + 1, marks: JSON.parse(init.body).marks};
    if (remote.revision === 1) { started.resolve(); await receipt.promise; }
    return Response.json({revision: remote.revision});
  };
  async function openEditor() {
    const widget = openWidget(host, fetchDraft, undefined, drafts);
    widget.render(video, {"split/review": {sharing: true, version: video.etag}});
    await widget.openShare.onclick();
    return widget;
  }
  const first = await openEditor();
  const pending = first.sync.onclick();
  await started.promise;
  first.render(null, {});
  const reopened = await openEditor();
  reopened.elements.get("rl-note").value = "new instruction";
  await reopened.elements.get("rl-add").onclick();
  assert.match(reopened.status.textContent, /60件/);
  reopened.elements.get("rl-list").children[0].children[0].children[3].onclick();
  await reopened.elements.get("rl-add").onclick();
  receipt.resolve();
  await pending;
  const local = host.widgetState.privateContent.redline[key];
  assert.equal(local.marks.length, 60);
  assert.equal(local.marks.at(-1).note, "new instruction");
  assert.deepEqual(local.deleted, [mark.id]);
  assert.deepEqual(local.known, [...existing.map(m => m.id), mark.id]);
  await reopened.sync.onclick();
  assert.deepEqual(remote.marks.map(m => m.id), local.marks.map(m => m.id));
});

for (const previous of ["sent", "unknown"]) {
  test(`a refused resend keeps the previous ${previous} state`, async () => {
    const host = {
      widgetState: {privateContent: {redline: {[key]: {marks: [mark], sent: {[mark.id]: previous}}}}},
      setWidgetState(state) { this.widgetState = structuredClone(state); },
    };
    const widget = openWidget(host, undefined, async () => ({isError: true}));
    const checkbox = widget.elements.get("rl-list").children[0].children[0].children[0].children[0];
    checkbox.checked = true;
    checkbox.onchange();
    await widget.send.onclick();
    assert.match(widget.status.textContent, /拒否/);
    assert.equal(host.widgetState.privateContent.redline[key].sent[mark.id], previous);
  });
}

test("switching videos during a shared save preserves a later deletion in the admin draft", async () => {
  const meta = {"split/review": {sharing: true, version: video.etag}};
  const host = sharingHost();
  let posts = 0;
  let remote = {revision: 0, marks: []};
  const fetchDraft = async (_url, init) => {
    if (init.method !== "POST") return Response.json(remote);
    posts++;
    remote = {revision: remote.revision + 1, marks: JSON.parse(init.body).marks};
    widget.render({...video, etag: '"v2"'}, {});
    return Response.json({revision: remote.revision});
  };
  const widget = openWidget(host, fetchDraft);
  widget.render(video, meta);
  await widget.openShare.onclick();
  await widget.sync.onclick();
  assert.deepEqual(remote.marks.map(m => m.id), [mark.id]);
  assert.deepEqual(host.widgetState.privateContent.redline[key].known, [mark.id]);
  assert.equal(widget.status.textContent, "");

  remote = {revision: remote.revision + 1, marks: []};
  const reopened = openWidget(host, fetchDraft);
  reopened.render(video, meta);
  await reopened.openShare.onclick();
  await reopened.sync.onclick();
  assert.equal(posts, 1);
  assert.deepEqual(host.widgetState.privateContent.redline[key].marks, []);
});

for (const interruption of ["video switch", "state save rejection"]) {
  test(`native send restores the previous widget context after ${interruption}`, async () => {
    const prior = interruption === "video switch" ? {modelContent: "previous message", imageIds: ["previous-file"]} : {};
    const messages = [];
    let interrupt = true;
    const host = {
      widgetState: {...prior, privateContent: {redline: {[key]: {marks: [mark]}}}},
      uploadFile: async () => ({fileId: "new-file"}),
      async setWidgetState(state) {
        if (interrupt && state.imageIds?.includes("new-file")) {
          interrupt = false;
          if (interruption === "state save rejection") throw Error("Save failed");
          widget.render({...video, etag: '"v2"'}, {});
        }
        this.widgetState = structuredClone(state);
      },
      async sendFollowUpMessage({prompt}) { messages.push(prompt); },
    };
    const widget = openWidget(host);
    await widget.send.onclick();
    assert.equal(interrupt, false);
    assert.deepEqual(messages, []);
    const {privateContent, ...context} = host.widgetState;
    assert.deepEqual(context, prior);
    assert.equal(privateContent.redline[key].marks[0].note, mark.note);
    assert.deepEqual(privateContent.redline[key].sent, {});

    widget.render(video, {});
    assert.equal(widget.send.disabled, false);
    await widget.send.onclick();
    assert.equal(messages.length, 1);
    assert.match(messages[0], /remove sign/);
    assert.equal(host.widgetState.modelContent, messages[0]);
    assert.deepEqual(host.widgetState.imageIds, ["new-file"]);
  });
}
