import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

// stats.js 在模块导入时会执行 init()：先给出最小浏览器全局桩，让初始化走「未登录」早退分支。
globalThis.localStorage = {
  getItem: () => null,
  setItem: () => {},
  removeItem: () => {},
};
globalThis.window = {
  addEventListener: () => {},
  removeEventListener: () => {},
  location: { href: "" },
};

const stats = await import("../../src/momentum_agent/static/js/stats.js");
const chat = await import("../../src/momentum_agent/static/js/chat.js");
const config = await import("../../src/momentum_agent/static/js/config.js");

const EVIL = '<img src=x onerror=alert(1)>';

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.className = "";
    this.value = "";
    this.title = "";
    this.src = "";
    this.alt = "";
    this.style = {};
    this.scrollTop = 0;
    this.scrollHeight = 10;
    this.attributes = {};
    this.children = [];
    this.childNodes = [];
    this._text = "";
    this.innerHTMLWrites = 0;
  }

  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((child) => (
      typeof child === "string" ? child : child.textContent
    )).join("");
  }

  set textContent(value) {
    this._text = String(value);
    this.children = [];
    this.childNodes = [];
  }

  get innerHTML() {
    return "";
  }

  set innerHTML(value) {
    this.innerHTMLWrites += 1;
    throw new Error(`innerHTML must not be assigned: ${value}`);
  }

  append(...nodes) {
    for (const node of nodes) {
      this.children.push(node);
      this.childNodes.push(node);
    }
  }

  appendChild(node) {
    this.append(node);
    return node;
  }

  replaceChildren(...nodes) {
    this._text = "";
    this.children = [...nodes];
    this.childNodes = [...nodes];
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  cloneNode(deep = false) {
    const copy = new FakeElement(this.tagName);
    copy.className = this.className;
    copy.value = this.value;
    copy.title = this.title;
    copy.src = this.src;
    copy.alt = this.alt;
    copy._text = this._text;
    if (deep) {
      copy.children = this.children.map((child) => (typeof child === "string" ? child : child.cloneNode(true)));
      copy.childNodes = [...copy.children];
    }
    return copy;
  }
}

function collectTags(root, out = []) {
  if (!root || typeof root !== "object") return out;
  if (root.tagName) out.push(root.tagName);
  for (const child of root.children || []) collectTags(child, out);
  return out;
}

function installDocument() {
  globalThis.document = {
    createElement: (tag) => new FakeElement(tag),
    getElementById: () => null,
  };
}

test("stats insights/summary/error render through DOM APIs and never parse payload HTML", async () => {
  installDocument();
  const list = new FakeElement("div");
  stats.renderInsightsPayload(list, {
    insights: [{
      icon: EVIL,
      title: EVIL,
      detail: EVIL,
      category: "focus",
      priority: 3,
    }],
  });
  assert.equal(list.innerHTMLWrites, 0);
  assert.equal(collectTags(list).includes("IMG"), false, "恶意 payload 不能变成 IMG 节点");
  assert.equal(list.textContent.includes(EVIL), true, "恶意内容只应作为文本出现");
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].className, "insight-item");

  stats.renderInsightsPayload(list, { summary: EVIL });
  assert.equal(list.innerHTMLWrites, 0);
  assert.equal(collectTags(list).includes("IMG"), false);
  assert.equal(list.textContent, EVIL);

  stats.renderInsightsFailure(list, new Error(EVIL));
  assert.equal(list.innerHTMLWrites, 0);
  assert.equal(collectTags(list).includes("IMG"), false);
  assert.equal(list.textContent.includes(EVIL), true);
  assert.match(list.textContent, /加载失败/);

  const source = await readFile(new URL("../../src/momentum_agent/static/js/stats.js", import.meta.url), "utf8");
  assert.doesNotMatch(source, /\.innerHTML\s*=/, "stats.js 不应再有任何 innerHTML 赋值");
});

test("config model options and error text use option elements/textContent", async () => {
  installDocument();
  const select = new FakeElement("select");
  const options = config.replaceModelOptions(select, [EVIL, "llama3.2"]);
  assert.equal(select.innerHTMLWrites, 0);
  assert.equal(options.length, 2);
  assert.deepEqual(select.children.map((option) => option.tagName), ["OPTION", "OPTION"]);
  assert.equal(select.children[0].value, EVIL);
  assert.equal(select.children[0].textContent, EVIL);
  assert.equal(select.children[1].value, "llama3.2");
  assert.equal(select.children[1].textContent, "llama3.2");
  assert.equal(collectTags(select).includes("IMG"), false);

  const errorSelect = new FakeElement("select");
  config.replaceModelOptions(errorSelect, [], `加载失败：${EVIL}`);
  assert.equal(errorSelect.innerHTMLWrites, 0);
  assert.equal(errorSelect.children.length, 1);
  assert.equal(errorSelect.children[0].tagName, "OPTION");
  assert.equal(errorSelect.children[0].textContent, `加载失败：${EVIL}`);
  assert.equal(collectTags(errorSelect).includes("IMG"), false);

  const source = await readFile(new URL("../../src/momentum_agent/static/js/config.js", import.meta.url), "utf8");
  assert.doesNotMatch(source, /\.innerHTML\s*=/, "config.js 不应再使用 innerHTML 拼 option");
});

test("chat tool indicator treats malicious tool names as text", async () => {
  installDocument();
  const indicator = chat.createToolIndicator(EVIL);
  assert.equal(indicator.innerHTMLWrites, 0);
  assert.equal(collectTags(indicator).includes("IMG"), false);
  assert.ok(collectTags(indicator).includes("SPAN"));
  assert.equal(indicator.textContent.includes(EVIL), true);
  assert.equal(indicator.textContent.endsWith("…"), true);
});

test("syncChatLog clones DOM nodes and never copies innerHTML", () => {
  const desktopLog = new FakeElement("div");
  const message = new FakeElement("div");
  message.textContent = EVIL;
  desktopLog.append(message);
  const mobileLog = new FakeElement("div");

  chat.syncChatLog(mobileLog, desktopLog);

  assert.equal(mobileLog.innerHTMLWrites, 0);
  assert.equal(mobileLog.children.length, 1);
  assert.notEqual(mobileLog.children[0], message, "移动端应是克隆节点，而不是共享引用");
  assert.equal(mobileLog.children[0].textContent, EVIL);
  assert.equal(collectTags(mobileLog).includes("IMG"), false);
  mobileLog.children[0].textContent = "changed";
  assert.equal(message.textContent, EVIL);
  assert.equal(mobileLog.scrollTop, mobileLog.scrollHeight);
});

test("app image preview and mobile chat sync no longer build/copy HTML strings", async () => {
  const source = await readFile(new URL("../../src/momentum_agent/static/js/app.js", import.meta.url), "utf8");
  assert.doesNotMatch(source, /mobileLog\.innerHTML\s*=\s*desktopLog\.innerHTML/);
  assert.doesNotMatch(source, /mobileLog\.innerHTML/);
  assert.doesNotMatch(source, /\.innerHTML\s*=\s*`\s*<img/);
  assert.match(source, /const img = document\.createElement\("img"\)/);
  assert.match(source, /img\.src = e\.target\.result/);
  assert.match(source, /img\.alt = "Preview"/);
  assert.match(source, /removeButton\.textContent = "×"/);
  assert.match(source, /item\.append\(img, removeButton\)/);
  assert.match(source, /syncChatLog\(mobileLog, desktopLog\)/);
  assert.match(source, /preview\.replaceChildren\(\)/);

  const chatSource = await readFile(new URL("../../src/momentum_agent/static/js/chat.js", import.meta.url), "utf8");
  assert.doesNotMatch(chatSource, /mobileLog\.innerHTML\s*=\s*chatLog\.innerHTML/);
});
