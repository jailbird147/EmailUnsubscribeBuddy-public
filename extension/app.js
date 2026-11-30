"use strict";

/*
 * EmailUnsubscribeBuddy - scanner page.
 *
 * This runs as a normal extension page in its own tab, not as a background page,
 * so a long scan is not cut short when the toolbar popup closes.
 *
 * It only reads: accounts, folders, message headers. Nothing is fetched from the
 * network, nothing is tagged, moved or deleted, and no cookie or credential is
 * touched. The result is a JSON inventory the user exports and keeps.
 */

const SKIP_FOLDER_TYPES = new Set(["trash", "junk", "drafts", "sent", "templates", "outbox"]);
const FETCH_CONCURRENCY = 4;
const TABLE_LIMIT = 300;

const $ = (id) => document.getElementById(id);

let lastInventory = null;

/* ------------------------------------------------------------------ helpers */

function clamp(value, low, high) {
  return Math.min(high, Math.max(low, value));
}

function setLog(text) {
  $("log").textContent = text || "";
}

function setProgress(done, total) {
  $("progressText").textContent = total ? `${done} of ${total} messages read` : `${done} messages read`;
  $("bar").style.width = (total ? Math.min(100, (done / total) * 100) : 0) + "%";
}

function flattenFolders(folders, out = []) {
  for (const folder of folders || []) {
    out.push(folder);
    if (folder.subFolders && folder.subFolders.length) flattenFolders(folder.subFolders, out);
  }
  return out;
}

async function mapLimit(items, limit, worker) {
  let next = 0;
  const runners = [];
  for (let i = 0; i < Math.min(limit, items.length); i += 1) {
    runners.push(
      (async () => {
        while (next < items.length) {
          const index = next;
          next += 1;
          await worker(items[index], index);
        }
      })()
    );
  }
  await Promise.all(runners);
}

function lowerHeaders(headers) {
  const map = {};
  for (const key of Object.keys(headers || {})) {
    const value = headers[key];
    map[key.toLowerCase()] = Array.isArray(value) ? value.join(", ") : String(value == null ? "" : value);
  }
  return map;
}

function parseAddress(raw) {
  const text = String(raw || "").trim();
  if (!text) return { email: "", name: "" };
  const first = text.split(",")[0].trim();
  const angle = first.match(/<([^>]+)>/);
  const email = (angle ? angle[1] : first).trim().replace(/^mailto:/i, "").toLowerCase();
  const name = angle ? first.slice(0, first.indexOf("<")).trim().replace(/^["']|["']$/g, "") : "";
  return { email, name };
}

function parseListUnsubscribe(raw) {
  const http = [];
  const mailto = [];
  const other = [];
  const value = String(raw || "");
  const push = (token) => {
    const clean = token.trim().replace(/^[<(]+|[>)]+$/g, "");
    if (!clean) return;
    const lower = clean.toLowerCase();
    if (lower.startsWith("http://") || lower.startsWith("https://")) {
      if (!http.includes(clean)) http.push(clean);
    } else if (lower.startsWith("mailto:")) {
      if (!mailto.includes(clean)) mailto.push(clean);
    } else if (other.length < 3) {
      other.push(clean);
    }
  };

  const bracketed = /<([^>]+)>/g;
  let match = bracketed.exec(value);
  while (match) {
    push(match[1]);
    match = bracketed.exec(value);
  }
  const loose = value.replace(/<[^>]*>/g, " ");
  for (const token of loose.split(/[\s,;]+/)) push(token);

  return { http, mailto, other };
}

/* ------------------------------------------------------------- mail fetching */

async function collectMessages(folderId, since, cap) {
  const collected = [];
  let list = await messenger.messages.query({ folderId, fromDate: new Date(since) });
  collected.push(...(list.messages || []));

  let guard = 0;
  while (collected.length < cap && guard < 200) {
    guard += 1;
    const listId = list && list.id;
    if (!listId) break;
    let next;
    try {
      next = await messenger.messages.continueList(listId);
    } catch (error) {
      break;
    }
    if (!next || !next.messages || next.messages.length === 0) break;
    collected.push(...next.messages);
    list = next;
  }

  return collected.slice(0, cap);
}

async function readHeaders(messageId) {
  const part = await messenger.messages.getFull(messageId);
  let headers = (part && part.headers) || {};
  if (Object.keys(headers).length === 0 && part && part.parts && part.parts[0]) {
    headers = part.parts[0].headers || {};
  }
  return headers;
}

/* ---------------------------------------------------------------- grouping */

function record(groups, task, headers) {
  const head = lowerHeaders(headers);
  const parsed = parseAddress(head.from || task.message.author);
  if (!parsed.email) return;

  const key = task.account.id + "\u0000" + parsed.email;
  let group = groups.get(key);
  if (!group) {
    group = {
      account: task.accountEmail,
      accountId: task.account.id,
      email: parsed.email,
      name: parsed.name || parsed.email,
      messages: 0,
      unread: 0,
      firstSeenMs: 0,
      lastSeenMs: 0,
      folders: [],
      subjects: [],
      unsubscribe: [],
      mailto: [],
      oneClick: false,
      listId: "",
      bulk: false,
    };
    groups.set(key, group);
  }

  if ((!group.name || group.name === group.email) && parsed.name) group.name = parsed.name;
  group.messages += 1;
  if (task.message.read === false) group.unread += 1;

  const when = task.message.date ? new Date(task.message.date).getTime() : 0;
  if (when) {
    if (!group.firstSeenMs || when < group.firstSeenMs) group.firstSeenMs = when;
    if (when > group.lastSeenMs) group.lastSeenMs = when;
  }

  if (task.folderLabel && !group.folders.includes(task.folderLabel)) group.folders.push(task.folderLabel);

  const subject = String(task.message.subject || "").trim().slice(0, 80);
  if (subject && group.subjects.length < 3 && !group.subjects.includes(subject)) group.subjects.push(subject);

  if (group.unsubscribe.length === 0 && group.mailto.length === 0) {
    const links = parseListUnsubscribe(head["list-unsubscribe"]);
    group.unsubscribe = links.http;
    group.mailto = links.mailto;
  }
  if (!group.listId && head["list-id"]) group.listId = head["list-id"].slice(0, 120);
  if (!group.oneClick && /list-unsubscribe\s*=\s*one-click/i.test(head["list-unsubscribe-post"] || "")) {
    group.oneClick = true;
  }
  if (/bulk|list|junk/i.test(head.precedence || "")) group.bulk = true;
  if (group.listId) group.bulk = true;
  if (group.unsubscribe.length || group.mailto.length) group.bulk = true;
}

/* --------------------------------------------------------------------- scan */

async function scan() {
  const days = clamp(parseInt($("days").value, 10) || 90, 1, 3650);
  const maxPerFolder = clamp(parseInt($("max").value, 10) || 800, 20, 20000);
  const includeArchives = $("archives").checked;
  const since = Date.now() - days * 86400000;

  $("scan").disabled = true;
  $("summary").textContent = "";
  $("tableWrap").hidden = true;
  $("exportPanel").hidden = true;
  lastInventory = null;
  setProgress(0, 0);
  setLog("Listing folders…");

  const accounts = await messenger.accounts.list(true);
  const accountRows = [];
  const plan = [];

  for (const account of accounts) {
    const identity = (account.identities || [])[0] || {};
    const accountEmail = identity.email || account.name || account.id;
    accountRows.push({
      id: account.id,
      name: account.name || "",
      email: identity.email || "",
      type: account.type || "",
    });
    for (const folder of flattenFolders(account.folders || [])) {
      if (SKIP_FOLDER_TYPES.has(folder.type)) continue;
      if (!includeArchives && folder.type === "archives") continue;
      plan.push({ account, accountEmail, folder });
    }
  }

  // Pass 1: message headers only, so we know the size of the job and can drop
  // duplicates (Gmail exposes the same message in Inbox, All Mail and labels).
  const tasks = [];
  const seen = new Set();
  for (const item of plan) {
    setLog(`Listing ${item.accountEmail} · ${item.folder.name || item.folder.type || "folder"}`);
    let messages = [];
    try {
      messages = await collectMessages(item.folder.id, since, maxPerFolder);
    } catch (error) {
      messages = [];
    }
    for (const message of messages) {
      const key = String(message.headerMessageId || `id:${message.id}`).toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      tasks.push({
        message,
        account: item.account,
        accountEmail: item.accountEmail,
        folderLabel: item.folder.name || item.folder.type || "folder",
      });
    }
  }

  // Pass 2: one header read per unique message.
  const groups = new Map();
  let done = 0;
  setProgress(0, tasks.length);
  await mapLimit(tasks, FETCH_CONCURRENCY, async (task) => {
    try {
      const headers = await readHeaders(task.message.id);
      record(groups, task, headers);
    } catch (error) {
      // Encrypted, partially downloaded or otherwise unreadable: skip it.
    }
    done += 1;
    if (done % 5 === 0 || done === tasks.length) setProgress(done, tasks.length);
  });

  const senders = [...groups.values()]
    .map((group) => ({
      account: group.account,
      accountId: group.accountId,
      email: group.email,
      name: group.name,
      messages: group.messages,
      unread: group.unread,
      firstSeen: group.firstSeenMs ? new Date(group.firstSeenMs).toISOString() : "",
      lastSeen: group.lastSeenMs ? new Date(group.lastSeenMs).toISOString() : "",
      folders: group.folders,
      subjects: group.subjects,
      oneClick: group.oneClick,
      bulk: group.bulk,
      listId: group.listId,
      unsubscribe: group.unsubscribe,
      mailto: group.mailto,
    }))
    .sort((a, b) => b.messages - a.messages || b.unread - a.unread);

  lastInventory = {
    app: "emailunsubscribe-buddy",
    format: 1,
    generatedAt: new Date().toISOString(),
    window: { days, maxPerFolder, includeArchives, since: new Date(since).toISOString() },
    accounts: accountRows,
    senders,
  };

  setLog("Done");
  renderSummary(lastInventory, tasks.length);
  renderTable(senders);
  $("json").value = JSON.stringify(lastInventory, null, 2);
  $("exportPanel").hidden = false;
  $("scan").disabled = false;
}

/* ------------------------------------------------------------------ render */

function renderSummary(inventory, scanned) {
  const senders = inventory.senders;
  const bulk = senders.filter((s) => s.bulk).length;
  const oneClick = senders.filter((s) => s.oneClick && s.unsubscribe.length).length;
  const unsub = senders.filter((s) => s.unsubscribe.length || s.mailto.length).length;

  const stats = [
    [scanned, "messages read"],
    [senders.length, "senders"],
    [bulk, "bulk / list senders"],
    [unsub, "offer an unsubscribe"],
    [oneClick, "one-click ready"],
  ];

  const box = $("summary");
  box.textContent = "";
  for (const [value, caption] of stats) {
    const div = document.createElement("div");
    div.className = "stat";
    const strong = document.createElement("b");
    strong.textContent = String(value);
    const span = document.createElement("span");
    span.textContent = caption;
    div.append(strong, span);
    box.appendChild(div);
  }
}

function cell(text, className) {
  const td = document.createElement("td");
  if (className) td.className = className;
  td.textContent = text;
  return td;
}

function senderLabel(sender) {
  if (sender.name && sender.name.toLowerCase() !== sender.email.toLowerCase()) {
    return `${sender.name} · ${sender.email}`;
  }
  return sender.email;
}

function unsubscribeMode(sender) {
  if (sender.oneClick && sender.unsubscribe.length) return "1-click POST";
  if (sender.unsubscribe.length) return "web page";
  if (sender.mailto.length) return "mailto";
  return "none";
}

async function copyText(text, button) {
  try {
    await navigator.clipboard.writeText(text);
    const previous = button.textContent;
    button.textContent = "Copied";
    setTimeout(() => {
      button.textContent = previous;
    }, 1200);
  } catch (error) {
    window.prompt("Copy this link:", text);
  }
}

function renderTable(senders) {
  const body = $("rows");
  body.textContent = "";
  const shown = senders.slice(0, TABLE_LIMIT);

  for (const sender of shown) {
    const row = document.createElement("tr");
    row.appendChild(cell(senderLabel(sender), "sender"));
    row.appendChild(cell(sender.account));
    row.appendChild(cell(String(sender.messages), "num"));
    row.appendChild(cell(String(sender.unread), "num"));
    row.appendChild(cell(unsubscribeMode(sender), "mode"));
    row.appendChild(cell((sender.lastSeen || "").slice(0, 10), "date"));

    const actions = document.createElement("td");
    const url = sender.unsubscribe[0] || sender.mailto[0] || "";
    if (url) {
      const button = document.createElement("button");
      button.className = "small";
      button.textContent = "Copy link";
      button.addEventListener("click", () => copyText(url, button));
      actions.appendChild(button);
    } else {
      actions.textContent = "—";
    }
    row.appendChild(actions);
    body.appendChild(row);
  }

  $("tableNote").textContent =
    senders.length > shown.length
      ? `Showing the top ${shown.length} of ${senders.length} senders. The full list is in the JSON export.`
      : "";
  $("tableWrap").hidden = false;
}

/* ------------------------------------------------------------------- events */

$("scan").addEventListener("click", () => {
  scan().catch((error) => {
    setLog("Scan failed: " + (error && error.message ? error.message : String(error)));
    $("scan").disabled = false;
  });
});

$("copyJson").addEventListener("click", (event) => {
  copyText($("json").value, event.currentTarget);
});

$("downloadJson").addEventListener("click", () => {
  if (!lastInventory) return;
  const stamp = new Date().toISOString().slice(0, 10);
  const blob = new Blob([JSON.stringify(lastInventory, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `inventory-${stamp}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
});
