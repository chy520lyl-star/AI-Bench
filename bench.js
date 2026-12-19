"use strict";
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const icon = id => '<svg class="icon" aria-hidden="true"><use href="#' + id + '"/></svg>';
const board = $("#board"), tools = $("#toolsPanel"), pop = $("#pop"), preview = $("#preview");
const automationDialog = $("#automation");
const toast = $("#toast"), message = $("#message");
const axes = {reasoning: "推理", visual: "画面"};
const complete = item => item.reasoning != null && item.visual != null;
const cards = new Map();
let mode = "auto", entries = [], folder = "", loaded = false, stopped = false, busy = false;
let filter = "all", sort = "total", query = "", visible = [], previewList = [], playing;
let toastTimer, sortTimer, saveTimer, inFlight, dirty = {}, statusText = "同步中…";
let providers = [], tasks = [], question = {text:"", source:"file"}, automationTab = "providers";
const selectedTaskIds = new Set();
let today = {}, autoPending = false, dayOnBoard = "";
const completion = $("#taskCompletion"), pageTitle = document.title;
const activeTaskRuns = new Map();
let completionHidden = false, tasksLoaded = false, submitting = false, syncVersion = 0, syncTimer;

$$("[data-icon]").forEach(item => item.outerHTML = icon(item.dataset.icon));
$("select", tools).innerHTML = $(".toolbar select").innerHTML;
const metadata = '<script type="application/json" id="bench-meta">\n' +
  JSON.stringify({channel:"演示渠道", model:"计数器-v1", answer_A:35, answer_B:34, allocation:[15,12,8]}, null, 2)
    .replace(/\[\s+15,\s+12,\s+8\s+\]/, "[15, 12, 8]") + "\n</script>";

function notify(text, warn = false) {
  clearTimeout(toastTimer);
  const host = automationDialog.open ? automationDialog : $("dialog[open]") || document.body;
  host.append(toast);
  toast.textContent = text;
  toast.classList.toggle("warn", warn);
  toast.hidden = false;
  toastTimer = setTimeout(() => toast.hidden = true, warn ? 7000 : 2600);
}
function status(text) {
  statusText = text;
  const error = text === "未保存";
  $$(".state").forEach(el => {
    el.classList.toggle("error", error);
    el.innerHTML = icon(error ? "close" : "sync") + text;
  });
  $$('[data-do="retry"]').forEach(el => el.hidden = !error);
}
async function request(path, data, asBlob = false) {
  let res;
  try {
    const options = {signal:AbortSignal.timeout(30000)};
    if (data !== undefined) {
      options.method = "POST";
      options.headers = {"X-AI-Bench":"1"};
      options.body = data instanceof File ? data : JSON.stringify(data);
    }
    res = await fetch(path, options);
  } catch {
    throw new Error("无法连接本机服务，请用桌面上的 AI_Bench 重新启动。");
  }
  if (!res.ok) {
    const info = await res.json().catch(() => ({}));
    throw new Error(info.error || "本机服务返回错误 " + res.status);
  }
  return asBlob ? res.blob() : res.json();
}

// Keep edits made during a write. A failed write is merged back under the latest values.
function enqueue(payload) {
  if (payload.ground_truth) dirty.ground_truth = payload.ground_truth;
  for (const [name, values] of Object.entries(payload.reviews || {})) {
    dirty.reviews ??= {};
    dirty.reviews[name] = {...dirty.reviews[name], ...values};
  }
  status("待保存");
  clearTimeout(saveTimer);
  saveTimer = setTimeout(flush, 270);
}
async function flush() {
  clearTimeout(saveTimer);
  if (inFlight) return inFlight;
  if (!Object.keys(dirty).length) return true;
  inFlight = (async () => {
    while (Object.keys(dirty).length) {
      const patch = dirty;
      dirty = {};
      status("保存中…");
      try {
        await request("/api/save?mode=" + mode, patch);
      } catch (err) {
        const latest = dirty;
        dirty = patch;
        enqueue(latest);
        clearTimeout(saveTimer);
        status("未保存");
        notify(err.message + " 请保留此页面，稍后重试保存。", true);
        return false;
      }
    }
    status("已保存");
    return true;
  })().finally(() => inFlight = null);
  return inFlight;
}
window.addEventListener("beforeunload", event => {
  if (inFlight || Object.keys(dirty).length) {
    event.preventDefault();
    event.returnValue = "";
  }
});
document.addEventListener("visibilitychange", () => {if (document.hidden) flush()});

function button(action, text, symbol = "", style = "") {
  return '<button class="btn ' + style + '" data-do="' + action + '">' +
     (symbol ? icon(symbol) : "") + text + "</button>";
}
function empty(title, note, actions, symbol = "folder") {
  message.hidden = false;
  message.innerHTML = icon(symbol) + "<h2></h2><p></p>" + actions;
  $("h2", message).textContent = title;
  $("p", message).textContent = note;
}
function resetFilters() {
  filter = "all";
  query = "";
  $$(".search input").forEach(input => input.value = "");
}
async function loadBoard(target = mode, clear = false) {
  if (busy || stopped) return false;
  busy = true;
  try {
    if (!await flush()) return false;
    const result = await request("/api/board?mode=" + target);
    if (mode !== result.mode || clear) resetFilters();
    clearTimeout(sortTimer);
    mode = result.mode;
    folder = result.folder;
    entries = result.entries;
    loaded = true;
    const demo = mode === "demo";
    const daily = mode === "daily";
    dayOnBoard = daily ? result.date : "";
    if (daily) autoPending = false;
    $("#dailySummary").hidden = !daily;
    $(".headline h1").textContent = daily ? "今日作品" : "作品榜单";
    $("#demoNote").hidden = !demo;
    $(".mode").hidden = !demo;
    $(".mode").innerHTML = icon("flask") + "示例模式";
    $(".mode").title = "示例分数仅供体验，点击切换到正式榜单";
    showDailyCount();
    $(".collection").textContent = demo ? "示例榜单" : daily ? "今日作品" : "正式榜单";
    const change = $('[data-do="switch"]', tools);
    change.hidden = !result.has_demo && !daily;
    change.innerHTML = icon(demo || daily ? "folder" : "flask") + (demo || daily ? "切换到正式榜单" : "查看示例榜单");
    $('[data-do="daily"]', tools).hidden = daily;
    $("#A").value = result.ground_truth.A;
    $("#B").value = result.ground_truth.B;
    $$("#truth input, #truth button").forEach(el => el.disabled = false);
    cards.clear();
    board.replaceChildren();
    for (const item of entries) cards.set(item, makeCard(item));
    render();
    status("已同步");
    return true;
  } catch (err) {
    if (!loaded) {
      status("同步失败");
      $$("#truth input, #truth button").forEach(el => el.disabled = true);
      empty("无法读取评测台", location.protocol === "file:" ? "请双击启动评测台.pyw，使用自动打开的本机地址。" : err.message,
        button("refresh", "重新读取", "refresh"));
    } else notify(err.message, true);
    return false;
  } finally {
    busy = false;
  }
}
function asset(path, item, extra) {
  return path + "?" + new URLSearchParams({mode, name:item.filename, v:item.version, ...extra});
}
function logo(item) {
  const marks = [[/gpt|openai|^o[1-9]/i,"openai"],[/claude|anthropic/i,"claude-color"],
    [/gemini|google/i,"gemini-color"],[/qwen|通义/i,"qwen-color"],[/deepseek|深度求索/i,"deepseek-color"],[/grok|xai/i,"grok"]];
  for (const text of [item.model, item.channel]) {
    const match = marks.find(([rx]) => rx.test(text));
    if (match) return '<span class="modelIcon ' + match[1] + '"><img alt="" src="icons/' + match[1] + '.svg"></span>';
  }
  return '<span class="modelIcon">' + icon("cube") + "</span>";
}
function buildRating(root, item) {
  const identity = document.createElement("div");
  identity.className = "identity";
  identity.innerHTML = logo(item) + '<div class="name"><h3></h3><p></p></div>' +
    '<div class="total" title="总分"><strong></strong> / 20</div>';
  $("h3", identity).textContent = item.model;
  $("p", identity).textContent = item.channel;
  identity.title = [item.model, item.channel, item.filename].join(" · ");
  const ratings = document.createElement("div");
  ratings.className = "ratings";
  for (const [key, label] of Object.entries(axes)) {
    const row = document.createElement("div");
    row.className = "rating " + key;
    row.innerHTML = '<span>' + label + '</span><div class="stars" role="group" aria-label="' + label + '评分"></div><output></output>';
    const stars = $(".stars", row);
    for (let n = 1; n <= 10; n++) {
      const star = document.createElement("button");
      star.innerHTML = icon("star");
      star.setAttribute("aria-label", label + " " + n + " 星");
      star.title = label + " " + n + " 分，再点一次清空";
      star.onclick = () => rate(item,key,n);
      stars.append(star);
    }
    ratings.append(row);
  }
  root.append(identity,ratings);
  paintRating(root, item);
}
function paintRating(root, item) {
  for (const key in axes) {
    const row = $("." + key, root);
    const value = item[key];
    const output = $("output", row);
    output.textContent = value ?? "—";
    output.classList.toggle("null", value === null);
    $$("button", row).forEach((star,i) => {
      star.classList.toggle("lit", i + 1 <= value);
      star.setAttribute("aria-pressed", String(i+1 === value));
    });
  }
  const total = $(".total strong", root);
  total.textContent = item.total ?? "—";
  total.classList.toggle("null",item.total === null);
}
function makeCard(item) {
  const el = document.createElement("article");
  el.className = "card";
  el.setAttribute("aria-label", item.model);
  el.innerHTML = '<button class="cover"><span class="fallback">正在生成预览…</span><img alt="" loading="lazy">' +
    '<span class="rank"></span><span class="expand">' + icon("expand") + '</span></button><div class="cardinfo"></div>';
  const cover = $(".cover",el), image = $("img",cover);
  cover.title = item.filename;
  cover.setAttribute("aria-label","预览作品 " + item.model + " · " + item.filename);
  cover.onclick = () => {
    previewList = visible.slice();
    play(item);
  };
  image.onload = () => {
    $(".fallback",cover).hidden = true;
    image.classList.add("ready");
  };
  image.onerror = () => {
    image.hidden = true;
    $(".fallback",cover).textContent = "预览未能生成，点击仍可试玩";
  };
  image.src = asset("/cover",item,{scale:devicePixelRatio > 2 && innerWidth > 1550 ? 2 : 1});
  buildRating($(".cardinfo",el), item);
  return el;
}
function updateStats() {
  const done = entries.filter(complete).length;
  const count = {all:entries.length, todo:entries.length-done, done};
  $("#progress").max = count.all || 1;
  $("#progress").value = done;
  $("#finished").textContent = done;
  $("#count").textContent = count.all;
  $$("[data-filter]").forEach(btn => {
    btn.setAttribute("aria-pressed", String(btn.dataset.filter === filter));
    $("span", btn).textContent = count[btn.dataset.filter];
  });
}
function descending(a,b,key) {
  return (b[key] ?? -Infinity) - (a[key] ?? -Infinity) || 0;
}
function render() {
  if (!loaded || stopped) return;
  updateStats();
  entries.sort((a,b) => descending(a,b,"total") || b.mtime-a.mtime ||
    (a.filename < b.filename ? -1 : a.filename > b.filename ? 1 : 0));
  entries.forEach((item,i) => {
    item.rank = i+1;
    const rank = $(".rank",cards.get(item));
    rank.className = "rank r" + item.rank;
    rank.innerHTML = (i < 3 ? icon("trophy") : "") + "#" + item.rank;
    rank.title = "综合排名 #" + item.rank;
  });
  visible = entries.filter(item => {
    const matches = [item.model,item.channel,item.filename].some(v => v.toLowerCase().includes(query));
    return matches && (filter === "all" || (filter === "done") === complete(item));
  }).sort((a,b) => descending(a,b,sort) || a.rank-b.rank);
  const keep = new Set(visible.map(item => cards.get(item)));
  for (const child of [...board.children]) if (!keep.has(child)) child.remove();
  visible.forEach((item,i) => {
    const card = cards.get(item);
    if (board.children[i] !== card) board.insertBefore(card,board.children[i] || null);
  });
  $("#summary").textContent = "显示 " + visible.length + " / " + entries.length + " 件作品";
  message.hidden = true;
  if (!entries.length && mode === "daily") empty("今天还没有生成作品","配置供应商与测试任务，运行成功后作品会自动出现在这里。",
    button("automation","自动测评","flask","primary") + button("switch","正式榜单","folder"),"flask");
  else if (!entries.length) empty("还没有收录作品","添加本地 HTML 文件，或将作品放入 entries 文件夹后刷新。",
    button("add","添加作品","plus","primary") + button("guide","查看作品元数据示例"));
  else if (!visible.length) empty("没有匹配的作品","试试其他关键词或评测状态。",button("clear","清除搜索"),"search");
}
function rate(item,key,n) {
  if (busy || stopped) return;
  item[key] = item[key] === n ? null : n;
  item.total = item.reasoning == null && item.visual == null ? null :
     Math.round(((item.reasoning ?? 0)+(item.visual ?? 0))*10)/10;
  paintRating(cards.get(item),item);
  if (playing === item) paintRating(preview,item);
  updateStats();
  enqueue({reviews:{[item.filename]:{[key]:item[key]}}});
  clearTimeout(sortTimer);
  sortTimer = setTimeout(render,900);
}

function play(item) {
  playing = item;
  const frame = document.createElement("iframe");
  frame.setAttribute("sandbox","allow-scripts");
  frame.setAttribute("referrerpolicy","no-referrer");
  frame.title = item.model;
  frame.src = asset("/work",item,{bridge:1});
  $("#stage").replaceChildren(frame);
  const side = $("aside");
  side.replaceChildren();
  buildRating(side,item);
  side.insertAdjacentHTML("beforeend",'<p>每项满分 10 星，再点已选星级可清空。</p><p class="detail"></p>' +
    '<div class="context"><span class="state"></span>' + button("retry","重试保存","","danger") +
    '</div>' + button("close","退出试玩","","primary exit"));
  $(".detail",side).textContent = item.filename;
  if (mode === "daily") {
    const snapshot = document.createElement("details");
    snapshot.innerHTML = '<summary>查看本次测试题</summary><pre></pre>';
    $(".detail",side).after(snapshot);
    snapshot.ontoggle = async () => {
      const text = $("pre",snapshot);
      if (!snapshot.open || text.textContent) return;
      text.textContent = "读取中…";
      try {text.textContent = (await request("/api/question?name="+encodeURIComponent(item.filename))).text}
      catch (err) {text.textContent = err.message}
    };
  }
  $(".pager span").textContent = (previewList.indexOf(item)+1) + " / " + previewList.length;
  $$(".pager button").forEach(btn => btn.disabled = previewList.length < 2);
  status(statusText);
  if (!preview.open) preview.showModal();
  preview.scrollTop = 0;
}
window.addEventListener("message", e => {
  if (preview.open && e.source === $("#stage iframe")?.contentWindow && e.data === "bench:exit") preview.close();
});
preview.addEventListener("close", () => {
  $("#stage").replaceChildren();
  playing = null;
  previewList = [];
});
function dialog(title, body) {
  if (tools.open) tools.close();
  $("#popTitle").textContent = title;
  $("#popContent").innerHTML = body;
  if (!pop.open) pop.showModal();
  pop.scrollTop = 0;
}
for (const panel of $$("dialog")) {
  panel.addEventListener("click", e => {
    if (e.target !== panel) return;
    const r = panel.getBoundingClientRect();
    if (e.clientX<r.left || e.clientX>r.right || e.clientY<r.top || e.clientY>r.bottom) panel.close();
  });
  panel.addEventListener("close", () => {
    if (panel.contains(toast)) document.body.append(toast);
  });
}
function showDailyCount() {
  const pill = $(".today-pill");
  pill.hidden = mode === "daily" || !today.count;
  $("span",pill).textContent = today.count || 0;
  $("#todayCount").textContent = today.count ? "（"+today.count+" 件）" : "（暂无）";
}
async function refreshDailyBoard() {
  if (!autoPending || !today.count || busy || preview.open || Object.keys(dirty).length || inFlight || stopped) return;
  autoPending = false;
  if (!await loadBoard("daily", mode !== "daily")) autoPending = true;
}
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, ch =>
    ({'&':"&amp;",'<':"&lt;",'>':"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
}
function runProgress(item) {
  const details = [];
  const elapsed = Number(item.elapsed_seconds);
  const received = Number(item.received_chars);
  if (Number.isFinite(elapsed) && elapsed >= 0) {
    details.push("耗时 " + Math.floor(elapsed).toLocaleString("zh-CN") + " 秒");
  }
  if (Number.isFinite(received) && received >= 0) {
    details.push(received === 0 ? "尚未收到正文" : "已接收正文 " + received.toLocaleString("zh-CN") + " 字符");
  }
  return details.join(" · ");
}
const runStates = {
  idle: ["未运行","minus"], queued: ["排队中","clock"], running: ["运行中","refresh"],
  success: ["已完成","check"], failed: ["失败","close"], cancelled: ["已取消","minus"]
};
const isActive = task => task.status === "queued" || task.status === "running";
const hasRun = task => Boolean(task.last_run_at) || isActive(task) || task.status === "failed";

function positionCompletion() {
  const anchor = automationDialog.open ? $(".automation-body") : $(".toolbar");
  if (completion.nextElementSibling !== anchor) anchor.before(completion);
  $('[data-do="completionResults"]',completion).hidden = automationDialog.open && automationTab === "today";
}
automationDialog.addEventListener("close", positionCompletion);

function renderTaskCompletion() {
  const runs = [...activeTaskRuns.values()];
  completion.hidden = stopped || completionHidden || !runs.length;
  if (completion.hidden) {
    document.title = pageTitle;
    return;
  }
  const count = status => runs.filter(t => t.status === status).length;
  const success = count("success"), failed = count("failed"), cancelled = count("cancelled");
  const pending = runs.filter(isActive).length;
  const tone = pending ? "running" : failed ? "failed" : cancelled ? "cancelled" : "success";
  const title = pending ? "评测进行中" : failed ? (success ? "评测结束，部分任务失败" : "评测失败")
    : cancelled ? (success ? "评测结束，有任务取消" : "评测已取消") : "评测已完成";
  const details = [];
  if (runs.length === 1) details.push(runs[0].name || runs[0].model);
  if (success) details.push(success + " 个成功");
  if (failed) details.push(failed + " 个失败");
  if (cancelled) details.push(cancelled + " 个取消");
  if (pending) details.push(pending + " 个运行中或排队中");
  else if (success && !failed) details.push("作品已加入今日榜单");
  else if (failed) {
    const firstFailure = runs.find(task => task.status === "failed");
    if (runs.length > 1 && firstFailure) details.push("失败任务：" + (firstFailure.name || firstFailure.model));
    if (runs.length === 1 && firstFailure?.last_error) details.push(firstFailure.last_error);
  }
  const summary = details.join(" · ");
  positionCompletion();
  if (completion.dataset.status !== tone) {
    completion.dataset.status = tone;
    $(".completion-icon",completion).innerHTML = icon(runStates[tone][1]);
  }
  const heading = $(".completion-title",completion), body = $(".completion-summary",completion);
  if (heading.textContent !== title) heading.textContent = title;
  if (body.textContent !== summary) body.textContent = body.title = summary;
  document.title = "【" + title + "】" + pageTitle;
}

// A run is identified by both task ID and the timestamp returned when it was queued.
function updateActiveTaskRuns(next) {
  const previous = new Map(tasks.map(t => [t.id,t]));
  const newRuns = [];
  for (const task of next) {
    const old = previous.get(task.id);
    if (!hasRun(task)) continue;
    if (isActive(task) || (tasksLoaded && (task.last_run_at !== old?.last_run_at ||
        (task.status === "failed" && old?.status !== "failed")))) {
      if (activeTaskRuns.get(task.id)?.last_run_at !== task.last_run_at || !activeTaskRuns.has(task.id))
        newRuns.push(task);
    }
  }
  if (newRuns.length && ![...activeTaskRuns.values()].some(isActive)) activeTaskRuns.clear();
  if (newRuns.length) completionHidden = false;
  for (const task of newRuns) activeTaskRuns.set(task.id,task);
  const byId = new Map(next.map(t => [t.id,t]));
  for (const [id,run] of activeTaskRuns) {
    const current = byId.get(id);
    if (!current || current.last_run_at !== run.last_run_at || !hasRun(current)) {
      activeTaskRuns.delete(id);
      continue;
    }
    if (isActive(run) && !isActive(current)) completionHidden = false;
    activeTaskRuns.set(id,current);
  }
  tasksLoaded = true;
  tasks = next;
  renderTaskCompletion();
}
function autoError(error) {
  const host = $("#automationError");
  if (!host) return;
  host.textContent = error?.message || String(error);
  host.hidden = false;
}
function setAutoTab(tab) {
  automationTab = tab;
  positionCompletion();
  $(".automation-body").scrollTop = 0;
  $$("[data-atab]", automationDialog).forEach(button =>
    button.setAttribute("aria-selected", String(button.dataset.atab === tab)));
  $$("[data-panel]", automationDialog).forEach(panel =>
    panel.hidden = panel.dataset.panel !== tab);
  updateAutomationBodyLayout();
}
function updateAutomationBodyLayout() {
  const fixedFooter = (automationTab === "providers" && !$("#providerListView").hidden) ||
    (automationTab === "tasks" && !$("#taskListView").hidden);
  $(".automation-body").classList.toggle("fixed-footer", fixedFooter);
}
function renderProviders() {
  const list = $("#providersList");
  if (!list) return;
  list.innerHTML = providers.length ? providers.map(item => {
    const models = item.models || [];
    const shown = models.slice(0,4).map(escapeHtml).join("、");
    const modelSummary = models.length > 4 ? shown + " 等 " + models.length + " 个模型" : shown;
    return '<div class="item"><div><strong>'+escapeHtml(item.name)+'</strong><small>'+
    escapeHtml(item.api_url)+" · "+escapeHtml(item.protocol)+" · "+
    modelSummary+(item.enabled?" · 已启用":" · 已停用")+
    (item.has_key?"":" · 缺少密钥")+'</small></div><div class="item-actions">'+
    '<button class="btn" data-op="editProvider" data-id="'+escapeHtml(item.id)+'">编辑</button>'+
    '<button class="btn danger" data-op="deleteProvider" data-id="'+escapeHtml(item.id)+'">删除</button></div></div>'
  }).join("") : '<div class="empty">还没有供应商，请先添加供应商配置。</div>';
}
function runDetails(item, record) {
  const status = Object.hasOwn(runStates,item.status) ? item.status : "idle";
  const [label,symbol] = runStates[status];
  const provider = providers.find(p=>p.id===item.provider_id);
  const name = item.name || item.model;
  const info = [provider?.name || "未知供应商"];
  if (name !== item.model) info.push(item.model);
  if (record) {
    const stamp = item.last_run_at || "";
    if (stamp) info.push((stamp.startsWith(today.date) ? "" : stamp.slice(0,10)+" ") + stamp.slice(11,19) + " 开始");
  } else {
    info.push(item.schedule==="daily" ? "每天 "+item.run_at :
      item.schedule==="interval" ? "每 "+item.interval_minutes+" 分钟" : "手动");
  }
  const progress = hasRun(item) ? runProgress(item) : "";
  const error = status === "failed" && item.last_error;
  return '<div class="run-info"><div class="run-heading"><strong title="'+escapeHtml(name)+'">'+escapeHtml(name)+'</strong>'+
    '<span class="run-status" data-status="'+status+'">'+icon(symbol)+label+'</span></div>'+
    '<small>'+escapeHtml(info.join(" · "))+'</small>'+
    (progress ? '<small class="run-progress">'+escapeHtml(progress)+'</small>' : '')+
    (error ? '<p class="run-error">'+escapeHtml(error)+'</p>' : '')+'</div>';
}
function renderTasks() {
  const list = $("#tasksList");
  const runnable = tasks.filter(t => t.enabled && !isActive(t));
  const runnableIds = new Set(runnable.map(t => t.id));
  for (const id of selectedTaskIds) if (!runnableIds.has(id)) selectedTaskIds.delete(id);
  const html = tasks.length ? tasks.map(item => {
    const id = escapeHtml(item.id);
    const canSelect = item.enabled && !isActive(item);
    const selected = selectedTaskIds.has(item.id);
    const action = isActive(item)
      ? '<button class="btn" data-op="cancelTaskRun" data-id="'+id+'">取消</button>'
      : '<button class="btn primary" data-op="runTask" data-id="'+id+'"'+(submitting || !item.enabled ? " disabled" : "")+'>运行</button>';
    const checkbox = '<input class="task-select" type="checkbox" data-op="selectTask" data-id="'+id+'" aria-label="选择任务 '+escapeHtml(item.name||item.model)+'"'+
      (selected ? ' checked' : '')+(!canSelect||submitting ? ' disabled' : '')+'>';
    return '<div class="item run-row">'+checkbox+runDetails(item,false)+'<div class="item-actions">'+action+
      '<button class="btn" data-op="editTask" data-id="'+id+'">编辑</button>'+
      '<button class="btn danger" data-op="deleteTask" data-id="'+id+'">删除</button></div></div>';
  }).join("") : '<div class="empty">还没有测试任务，请新建任务。</div>';
  if (list.innerHTML !== html) list.innerHTML = html;
  renderTaskSelection();
}
function renderTaskSelection() {
  const runnableCount = tasks.filter(t => t.enabled && !isActive(t)).length;
  const count = selectedTaskIds.size;
  $("#taskSelectionCount").textContent = "已选 " + count + " 个可运行任务，共 " + runnableCount + " 个可选";
  $('[data-op="selectAllTasks"]').disabled = submitting || !runnableCount || count === runnableCount;
  $('[data-op="clearSelectedTasks"]').disabled = submitting || !count;
  $('[data-op="runSelectedTasks"]').disabled = submitting || !count;
  $('[data-op="runSelectedTasks"]').textContent = count ? "运行已选任务（" + count + "）" : "运行已选任务";
}
function renderRuns() {
  const list = $("#runsList");
  const recent = tasks.filter(hasRun).sort((a,b)=>(b.last_run_at||"").localeCompare(a.last_run_at||""));
  const html = recent.length ? recent.map(item=>{
    const available = item.status === "success" && item.filename && item.last_run_at?.startsWith(today.date);
    const action = available ? '<button class="btn view-result" data-do="viewResult" data-id="'+escapeHtml(item.id)+
      '" title="'+escapeHtml(item.filename)+'">'+icon("expand")+'查看作品</button>' : "";
    return '<div class="item run-row">'+runDetails(item,true)+action+'</div>';
  }).join("") : '<div class="empty">还没有运行记录。</div>';
  if (list.innerHTML !== html) list.innerHTML = html;
}
function fillTaskForm() {
  resetTaskModelCheck();
  const ps=$("#taskForm [name=provider_id]"); if(!ps) return;
  const current=ps.value;
  ps.innerHTML='<option value="">请选择供应商</option>'+providers.filter(p=>p.enabled).map(p=>
    '<option value="'+escapeHtml(p.id)+'">'+escapeHtml(p.name)+(p.has_key?"":"（缺少密钥）")+'</option>').join("");
  ps.value=providers.some(p=>p.id===current&&p.enabled)?current:(providers.find(p=>p.enabled)?.id||"");
  const provider=providers.find(p=>p.id===ps.value), ms=$("#taskForm [name=model]");
  ms.innerHTML=(provider?.models||[]).map(m=>'<option value="'+escapeHtml(m)+'">'+escapeHtml(m)+"</option>").join("");
}
const taskModelStatus = $("#taskModelStatus"), checkModelButton = $('[data-op="checkTaskModel"]');
let taskModelCheckVersion = 0;
function resetTaskModelCheck() {
  taskModelCheckVersion++;
  checkModelButton.disabled = false;
  taskModelStatus.textContent = "";
  taskModelStatus.classList.remove("error");
}
async function checkTaskModel() {
  const form = $("#taskForm"), fields = form.elements;
  const provider = providers.find(p => p.id === fields.provider_id.value);
  if (!provider || !fields.model.reportValidity()) return;
  const version = ++taskModelCheckVersion;
  const {id, api_url, protocol} = provider;
  const current = fields.model.value;
  checkModelButton.disabled = true;
  taskModelStatus.classList.remove("error");
  taskModelStatus.textContent = "正在核对供应商模型列表…";
  try {
    const {models} = await request("/api/providers/models", {id, api_url, protocol});
    if (version !== taskModelCheckVersion) return;
    const listed = new Set(models);
    if (listed.has(current)) {
      taskModelStatus.textContent = "供应商本次列出了该模型。仅核对列表，未测试生成。";
    } else {
      const alternatives = provider.models.filter(m => listed.has(m)).slice(0, 3);
      taskModelStatus.classList.add("error");
      taskModelStatus.textContent = "供应商本次未列出所选模型。" + (alternatives.length
        ? "已保存且在列表中的模型有 " + alternatives.join("、") + "。"
        : "可在「供应商」中更新模型列表。");
    }
  } catch (error) {
    if (version !== taskModelCheckVersion) return;
    taskModelStatus.classList.add("error");
    taskModelStatus.textContent = "无法核对模型。" + error.message;
  } finally {
    if (version === taskModelCheckVersion) checkModelButton.disabled = false;
  }
}
function updateScheduleFields() {
  const v=$("#taskForm [name=schedule]").value;
  $("#taskForm [name=run_at]").closest("label").hidden=v!=="daily";
  $("#taskForm [name=interval_minutes]").closest("label").hidden=v!=="interval";
}
async function loadAutomationData() {
  try {
    const taskForm = $("#taskForm");
    const [providerData, problem]=await Promise.all([request("/api/providers"), request("/api/question"), syncRuns(true)]);
    const preserveTaskForm = taskForm && !taskForm.hidden;
    const taskFormValues = preserveTaskForm
      ? [...taskForm.elements].filter(field => field.name).map(field => ({
        name:field.name, value:field.value, checked:field.type === "checkbox" ? field.checked : undefined
      })) : [];
    providers=providerData.providers||[]; question=problem;
    $("#questionText").value=question.text||"";
    $("#questionSource").textContent="来源："+String(question.source||"测试题.txt").split(/[\\/]/).pop();
    renderProviders();renderTasks();renderRuns();
    if (preserveTaskForm) {
      const saved = new Map(taskFormValues.map(field => [field.name, field]));
      const provider = saved.get("provider_id");
      if (provider) $("#taskForm [name=provider_id]").value=provider.value;
      fillTaskForm();
      for (const field of taskForm.elements) {
        if (!field.name) continue;
        const previous = saved.get(field.name);
        if (!previous) continue;
        if (field.type === "checkbox") field.checked=previous.checked;
        else if (field.tagName !== "SELECT" || [...field.options].some(option => option.value === previous.value)) field.value=previous.value;
      }
      updateScheduleFields();
    } else fillTaskForm();
    return true;
  } catch(e){autoError(e);return false}
}
async function openAutomation(tab="providers") {
  if(!automationDialog.open) automationDialog.showModal();
  setAutoTab(tab); await loadAutomationData();
}

function guide() {
  dialog("使用说明",'<div class="help"><h3>1. 生成或添加作品</h3><p>在「自动测评」里添加供应商、检查测试题并新建任务。生成的作品会进入今日榜单，次日清理。也可以手动添加可信的离线 HTML 作品，原件会保存在 entries 中。</p></div>' +
    '<div class="help"><h3>2. 试玩并点星</h3><p>点击封面进入预览。推理、画面各 10 分，单项也参与排名。再次点击已选星级即可清空。按 Esc 退出。</p></div>' +
    '<div class="help"><h3>3. 导出综合榜</h3><p>在工具中设置 A、B 标准答案，等状态显示已保存后导出。CSV 包含当前作品集的全部作品。示例数据独立保存。</p></div>' +
    '<div class="help meta"><h3>作品元数据示例</h3><p>放在作品的 &lt;head&gt; 中，按实际结果填写各字段。</p></div><pre></pre>' +
    button("copy","复制元数据示例","copy","primary"));
  $("pre",pop).textContent = metadata;
}
const providerForm = $("#providerForm"), modelField = $("#providerModels");
const fetchButton = $('[data-op="fetchModels"]', providerForm);
const undoButton = $('[data-op="undoFetch"]', providerForm);
const modelStatus = $("#modelStatus");
let catalogVersion = 0, beforeFetch = "";

function modelIds(text) {
  return [...new Set(text.split(/[\n,，]/).map(model => model.trim()).filter(Boolean))];
}
function missingModelNotice(existing, models) {
  const listed = new Set(models);
  const missing = existing.filter(id => !listed.has(id));
  if (!missing.length) return "";
  const sample = missing.slice(0, 3).map(id => id.replace(/^(.{28}).+/su, "$1…")).join("、");
  return "供应商本次未列出 "+missing.length+" 个原有模型（"+sample+(missing.length > 3 ? " 等" : "")+"），已保留，请核对。";
}
function setCatalogBusy(busy) {
  fetchButton.disabled = busy;
  $("span", fetchButton).textContent = busy ? "正在获取…" : "自动获取模型";
  $('[type="submit"]', providerForm).disabled = busy;
}
function resetCatalog() {
  // A slow response belongs only to the provider and connection that requested it.
  catalogVersion++;
  setCatalogBusy(false);
  beforeFetch = "";
  undoButton.hidden = true;
  modelStatus.textContent = "";
  modelStatus.classList.remove("error");
}
function closeProviderForm() {
  resetCatalog();
  providerForm.elements.api_key.value = "";
  providerForm.hidden = true;
  $("#providerListView").hidden = false;
  providerForm.dataset.editId = "";
  updateAutomationBodyLayout();
  $(".automation-body").scrollTop = 0;
}
function newProvider() {
  resetCatalog();
  const f=$("#providerForm"); f.hidden=false; $("#providerListView").hidden=true; f.reset(); f.dataset.editId="";
  updateAutomationBodyLayout();
  f.dataset.originalUrl=""; f.dataset.hasKey="false";
  f.querySelector("h3").textContent="添加供应商";
  f.querySelector("[name=timeout]").value="600";
  f.querySelector("[name=api_key]").required=true;
  f.querySelector("[name=api_key]").placeholder="输入 API Key";
  updateProviderKeyRequirement();
  $(".automation-body").scrollTop = 0;
  f.querySelector('[name="name"]').focus({preventScroll:true});
}
function editProvider(id) {
  const item=providers.find(p=>p.id===id); if(!item)return;
  resetCatalog();
  const f=$("#providerForm"); f.hidden=false; $("#providerListView").hidden=true; f.dataset.editId=id;
  updateAutomationBodyLayout();
  f.dataset.originalUrl=item.api_url; f.dataset.hasKey=String(item.has_key===true);
  f.querySelector("h3").textContent="编辑供应商";
  ["name","api_url","protocol","timeout"].forEach(k=>f.querySelector("[name="+k+"]").value=item[k]??"");
  f.querySelector("[name=models]").value=(item.models||[]).join("\n");
  f.querySelector("[name=enabled]").checked=item.enabled!==false;
  f.querySelector("[name=api_key]").value="";
  updateProviderKeyRequirement();
  $(".automation-body").scrollTop = 0;
  f.querySelector('[name="name"]').focus({preventScroll:true});
}
function updateProviderKeyRequirement() {
  const f=$("#providerForm"), key=f.querySelector("[name=api_key]"), url=f.querySelector("[name=api_url]");
  const canReuse=Boolean(f.dataset.editId && f.dataset.hasKey==="true" &&
    url.value.trim()===f.dataset.originalUrl);
  key.required=!canReuse;
  key.placeholder=canReuse?"留空以保留现有密钥":"输入 API Key";
  url.placeholder = f.elements.protocol.value === "responses"
    ? "https://example.com/v1/responses" : "https://example.com/v1/chat/completions";
}
async function fetchProviderModels() {
  const {api_url: url, api_key: key, protocol} = providerForm.elements;
  updateProviderKeyRequirement();
  if (!url.reportValidity() || !key.reportValidity()) return;
  const version = ++catalogVersion;
  const payload = {api_url:url.value.trim(), protocol:protocol.value,
    id:providerForm.dataset.editId || undefined, api_key:key.value || undefined};
  modelStatus.classList.remove("error");
  setCatalogBusy(true);
  modelStatus.textContent = "正在向供应商读取模型列表。";
  $("#automationError").hidden = true;
  try {
    const {models, catalog_path} = await request("/api/providers/models", payload);
    if (version !== catalogVersion) return;
    const existing = modelIds(modelField.value);
    const combined = [...new Set([...existing, ...models])];
    const added = combined.length - existing.length;
    const merged = combined.join("\n");
    if (modelField.value !== merged) {
      beforeFetch = modelField.value;
      modelField.value = merged;
      undoButton.hidden = false;
    }
    const summary = "获取到 "+models.length+" 个模型，新增 "+added+" 个。";
    const generationPath = payload.protocol === "responses" ? "/v1/responses" : "/v1/chat/completions";
    modelStatus.textContent = summary + missingModelNotice(existing, models) + (catalog_path === "/v1/models"
      ? "已从 /v1/models 获取，生成地址未修改。请核对供应商是否要求使用 "+generationPath+"。"
      : "可继续手动编辑。");
  } catch (error) {
    if (version !== catalogVersion) return;
    const outdated = ["请指定要操作的供应商或任务", "未知操作"].includes(error.message);
    modelStatus.textContent = outdated
      ? "当前运行的评测服务尚未更新。请先保存手填内容，再到「工具 → 停止服务」，然后双击桌面 AI_Bench 重新打开。"
      : error.message + " 可手动填写模型 ID。";
    modelStatus.classList.add("error");
  } finally {
    if (version === catalogVersion) setCatalogBusy(false);
  }
}
function newTask() {
  const f=$("#taskForm"); f.hidden=false; $("#taskListView").hidden=true; f.reset(); f.dataset.editId="";
  updateAutomationBodyLayout();
  f.querySelector("[name=follow]").checked=true;
  f.querySelector("[name=prompt]").value=question.text||"";
  f.querySelector("[name=prompt]").closest("label").hidden=true;
  f.querySelector("h3").textContent="新建任务";
  fillTaskForm(); updateScheduleFields();
  $(".automation-body").scrollTop = 0;
  f.querySelector('[name="name"]').focus({preventScroll:true});
}
function editTask(id) {
  const task=tasks.find(item=>item.id===id);
  if(!task)return;
  const f=$("#taskForm");
  f.hidden=false;$("#taskListView").hidden=true;f.dataset.editId=id;
  updateAutomationBodyLayout();
  f.querySelector("[name=name]").value=task.name||"";
  f.querySelector("[name=provider_id]").value=task.provider_id;
  fillTaskForm();
  f.querySelector("[name=model]").value=task.model;
  f.querySelector("[name=schedule]").value=task.schedule||"manual";
  f.querySelector("[name=run_at]").value=task.run_at||"09:00";
  f.querySelector("[name=interval_minutes]").value=task.interval_minutes||60;
  f.querySelector("[name=enabled]").checked=task.enabled!==false;
  f.querySelector("[name=follow]").checked=task.prompt==null;
  f.querySelector("[name=prompt]").value=task.prompt||question.text||"";
  f.querySelector("[name=prompt]").closest("label").hidden=task.prompt==null;
  f.querySelector("h3").textContent="编辑任务";
  updateScheduleFields();
  $(".automation-body").scrollTop = 0;
  f.querySelector('[name="name"]').focus({preventScroll:true});
}
function closeTaskForm() {
  resetTaskModelCheck();
  const form = $("#taskForm");
  form.hidden = true;
  form.dataset.editId = "";
  $("#taskListView").hidden = false;
  updateAutomationBodyLayout();
  $(".automation-body").scrollTop = 0;
}
// Keep watching scheduled and manual runs, including jobs longer than five minutes.
// Ignore older snapshots if a manual refresh or submission overtakes them.
async function syncRuns(manual = false) {
  if (stopped || submitting) return;
  clearTimeout(syncTimer);
  const version = ++syncVersion;
  try {
    const [result, daily] = await Promise.all([request("/api/tasks"), request("/api/daily")]);
    if (version !== syncVersion || stopped) return;
    if (today.date && today.date !== daily.date) activeTaskRuns.clear();
    if (daily.count && today.revision && today.revision !== daily.revision) autoPending = true;
    today = daily;
    showDailyCount();
    updateActiveTaskRuns(result.tasks || []);
    renderTasks();
    renderRuns();
    if (autoPending) await refreshDailyBoard();
  } catch (error) {
    if (version !== syncVersion) return;
    if (manual) autoError(error);
    if (tasks.some(isActive) && !completion.hidden)
      $(".completion-summary",completion).textContent = "暂时无法获取进度，正在重试…";
  } finally {
    if (version === syncVersion && !stopped)
      syncTimer = setTimeout(syncRuns, tasks.some(isActive) ? 2000 : 3500);
  }
}

async function submitTasks(ids) {
  if (submitting) return;
  submitting = true;
  clearTimeout(syncTimer);
  ++syncVersion;
  $("#automationError").hidden = true;
  renderTasks();
  const queued = [];
  try {
    for (const id of ids) {
      const {task} = await request("/api/tasks/run", {id});
      queued.push(task);
    }
  } catch (error) {
    autoError("已提交 " + queued.length + " / " + ids.length + " 个任务。" + error.message);
    $(".automation-body").scrollTop = 0;
  } finally {
    submitting = false;
    if (queued.length) {
      if (![...activeTaskRuns.values()].some(isActive)) activeTaskRuns.clear();
      completionHidden = false;
      const latest = new Map(tasks.map(t => [t.id,t]));
      for (const task of queued) {
        activeTaskRuns.set(task.id, task);
        latest.set(task.id, task);
      }
      tasks = [...latest.values()];
      renderTaskCompletion();
      renderRuns();
    }
    renderTasks();
    await syncRuns();
  }
}
async function runTask(id) {
  if (confirm("运行此任务会向供应商发送测试题，可能产生 API 费用。继续吗？"))
    await submitTasks([id]);
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) syncRuns();
});
preview.addEventListener("close", () => {
  if (autoPending) setTimeout(refreshDailyBoard, 0);
});
$("#taskForm [name=follow]").onchange = event => {
  const prompt = $("#taskForm [name=prompt]").closest("label");
  prompt.hidden = event.target.checked;
  if (event.target.checked) $("#taskForm [name=prompt]").value = question.text || "";
};
async function runSelectedTasks() {
  const selected = tasks.filter(t => selectedTaskIds.has(t.id) && t.enabled && !isActive(t));
  if (!selected.length) return notify("请先选择要运行的任务",true);
  const names = selected.slice(0,3).map(t => t.name || t.model).join("、");
  const more = selected.length > 3 ? " 等 " + selected.length + " 个任务" : "";
  if (confirm("将运行已选的 "+selected.length+" 个任务（"+names+more+"），可能产生 API 费用。继续吗？")) {
    selectedTaskIds.clear();
    renderTasks();
    await submitTasks(selected.map(t => t.id));
  }
}
function selectAllRunnableTasks() {
  tasks.filter(task => task.enabled && !isActive(task)).forEach(task => selectedTaskIds.add(task.id));
  renderTasks();
}
function clearSelectedTasks() {
  selectedTaskIds.clear();
  renderTasks();
}
async function saveQuestion(reset=false) {
  if(reset&&!confirm("恢复后将使用测试题.txt，继续吗？"))return;
  try {
    question=reset?await request("/api/question/reset",{}):await request("/api/question",{text:$("#questionText").value});
    $("#questionText").value=question.text; $("#questionSource").textContent="来源："+String(question.source).split(/[\\/]/).pop();
    notify(reset?"已恢复默认测试题":"测试题已保存");
  } catch(e){autoError(e)}
}
$("#questionForm").onsubmit=e=>{e.preventDefault();saveQuestion()};
providerForm.addEventListener("input", ({target}) => {
  if (["api_url","api_key","protocol"].includes(target.name)) {
    resetCatalog();
    updateProviderKeyRequirement();
  } else if (target === modelField) {
    beforeFetch = "";
    undoButton.hidden = true;
    if (!fetchButton.disabled) modelStatus.textContent = "";
  }
});
providerForm.onsubmit=async e=>{
  e.preventDefault();
  if (fetchButton.disabled) return;
  const f=e.currentTarget,d=Object.fromEntries(new FormData(f).entries());
  d.id=f.dataset.editId||undefined; d.models=modelIds(d.models);
  d.enabled=f.querySelector("[name=enabled]").checked; d.timeout=Number(d.timeout||600);
  if(!d.api_key&&d.id)delete d.api_key;
  try{await request("/api/providers",d);closeProviderForm();await loadAutomationData();notify("供应商已保存")}
  catch(err){autoError(err)}
};
$("#taskForm").onsubmit=async e=>{
  e.preventDefault(); const f=e.currentTarget;
  const d={id:f.dataset.editId||undefined,name:f.querySelector("[name=name]").value.trim(),
    provider_id:f.querySelector("[name=provider_id]").value,model:f.querySelector("[name=model]").value,
    schedule:f.querySelector("[name=schedule]").value,run_at:f.querySelector("[name=run_at]").value,
    interval_minutes:Number(f.querySelector("[name=interval_minutes]").value||0),enabled:f.querySelector("[name=enabled]").checked,
    prompt:f.querySelector("[name=follow]").checked?null:f.querySelector("[name=prompt]").value};
  try{const r=await request("/api/tasks",d);closeTaskForm();await loadAutomationData();notify("任务已保存");if(e.submitter?.value==="run")await runTask(r.task.id)}
  catch(err){autoError(err)}
};
$("#taskForm [name=provider_id]").onchange=fillTaskForm;
$("#taskForm [name=model]").onchange=resetTaskModelCheck;
$("#taskForm [name=schedule]").onchange=updateScheduleFields;
$$("[data-atab]",automationDialog).forEach(b=>b.onclick=()=>setAutoTab(b.dataset.atab));
automationDialog.addEventListener("click",async e=>{
  const b=e.target.closest("[data-op]"); if(!b)return; const op=b.dataset.op,id=b.dataset.id;
  try {
    if(op==="newProvider")newProvider();
    else if(op==="cancelProvider")closeProviderForm();
    else if(op==="fetchModels")await fetchProviderModels();
    else if(op==="undoFetch"){
      modelField.value=beforeFetch;
      resetCatalog();
      modelStatus.textContent="已恢复获取前的模型列表。";
    }
    else if(op==="editProvider")editProvider(id);
    else if(op==="deleteProvider"&&confirm("删除这个供应商？")){await request("/api/providers/delete",{id});await loadAutomationData();notify("供应商已删除")}
    else if(op==="newTask")newTask();
    else if(op==="editTask")editTask(id);
    else if(op==="cancelTask")closeTaskForm();
    else if(op==="checkTaskModel")await checkTaskModel();
    else if(op==="runTask")runTask(id);
    else if(op==="cancelTaskRun"){await request("/api/tasks/cancel",{id});await syncRuns(true)}
    else if(op==="deleteTask"&&confirm("删除这个任务？")){await request("/api/tasks/delete",{id});await loadAutomationData();notify("任务已删除")}
    else if(op==="resetQuestion")saveQuestion(true);
    else if(op==="refreshTasks")await syncRuns(true);
    else if(op==="selectAllTasks")selectAllRunnableTasks();
    else if(op==="clearSelectedTasks")clearSelectedTasks();
    else if(op==="runSelectedTasks")runSelectedTasks();
    else if(op==="openDaily"){automationDialog.close();loadBoard("daily",true)}
  } catch(err){autoError(err)}
});
$("#tasksList").addEventListener("change", event => {
  const input = event.target.closest('input[data-op="selectTask"]');
  if (!input) return;
  if (input.checked) selectedTaskIds.add(input.dataset.id);
  else selectedTaskIds.delete(input.dataset.id);
  renderTaskSelection();
});

function add() {
  dialog("添加作品",'<button class="dropzone" data-do="pick">' + icon("upload") +
    '<b>选择文件或拖放至此</b><span>支持多个 UTF-8 编码的 .html 文件</span></button>' +
    '<p class="muted">仅添加来源可信的作品。文件将复制到本机正式榜单目录，已有同名文件会跳过。</p>' +
    '<div class="filepath"></div><div class="split">' + button("copyPath","复制路径","copy") +
    button("refresh","刷新作品","refresh") + '</div><button class="link" data-do="guide">查看作品元数据示例</button>');
  $(".filepath",pop).textContent = folder;
  const zone = $(".dropzone");
  zone.ondragover = e => {e.preventDefault();zone.classList.add("drag")};
  zone.ondragleave = () => zone.classList.remove("drag");
  zone.ondrop = e => {e.preventDefault();importFiles([...e.dataTransfer.files])};
}
async function importFiles(files) {
  if (!files.length || busy) return;
  busy = true;
  const errors = [];
  let added = 0;
  try {
    if (!await flush()) return;
    for (const file of files) {
      const label = $(".dropzone b");
      if (label) label.textContent = "正在添加 " + (added + errors.length + 1) + " / " + files.length;
      try {
        await request("/api/import?name=" + encodeURIComponent(file.name), file);
        added++;
      } catch (err) {errors.push(file.name + " · " + err.message)}
    }
  } finally {busy = false}
  if (pop.open) pop.close();
  if (added && !await loadBoard("live",true)) return;
  notify("已添加 " + added + " 件作品" + (errors.length ? "，跳过 " + errors.length + " 件\n" + errors.slice(0,3).join("\n") : ""), !!errors.length);
}
$("#files").onchange = e => {importFiles([...e.target.files]);e.target.value = ""};
$("#truth").onsubmit = async e => {
  e.preventDefault();
  if (busy) return;
  enqueue({ground_truth:{A:$("#A").valueAsNumber,B:$("#B").valueAsNumber}});
  if (await flush()) notify("标准答案已保存");
};
$$(".search input").forEach(input => input.oninput = () => {
  $$(".search input").forEach(el => el.value = input.value);
  query = input.value.trim().toLowerCase();
  render();
});
$$(".sorting select").forEach(select => select.onchange = () => {
  sort = select.value;
  $$(".sorting select").forEach(el => el.value = sort);
  render();
});
function theme(dark) {
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  const btn = $("#theme");
  btn.innerHTML = icon(dark ? "sun" : "moon");
  btn.title = dark ? "浅色模式" : "深色模式";
  btn.setAttribute("aria-label",btn.title);
}
$("#theme").onclick = () => {
  theme(document.documentElement.dataset.theme !== "dark");
  try {localStorage.setItem("bench-theme", document.documentElement.dataset.theme)} catch {}
};
try {theme(localStorage.getItem("bench-theme") === "dark")} catch {}

async function download() {
  if (!loaded || !await flush()) return;
  const data = await request("/api/export?mode=" + mode,undefined,true);
  const link = document.createElement("a");
  link.href = URL.createObjectURL(data);
  link.download = mode === "demo" ? "AI_Bench_示例榜单.csv" :
    mode === "daily" ? "AI_Bench_今日榜单_" + dayOnBoard + ".csv" : "AI_Bench_榜单.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href),30000);
}
async function shutdown() {
  if (busy || !await flush()) return;
  try {
    const result = await request("/api/stop",{});
    if (!result.stopped) throw new Error();
    stopped = true;
    clearTimeout(syncTimer);
    renderTaskCompletion();
    pop.close();
    clearTimeout(sortTimer);
    board.replaceChildren();
    $$(".toolbar,.headline,.floating,.actions,#demoNote,#dailySummary").forEach(el => el.hidden = true);
    empty("评测服务已停止","可以关闭此页，下次双击 AI_Bench 继续评测。","","power");
  } catch {
    pop.close();
    notify("未确认停止，请刷新作品检查本机服务。",true);
  }
}
document.addEventListener("click",async e => {
  const b = e.target.closest("button");
  if (!b || stopped) return;
  const {filter:chosen,view,do:action} = b.dataset;
  if (chosen) {filter = chosen;render()}
  if (view) {
    board.classList.toggle("list",view==="list");
    $$("[data-view]").forEach(btn => btn.setAttribute("aria-pressed",String(btn===b)));
  }
  try {
    switch (action) {
      case "clear":resetFilters();render();break;
      case "add":add();break;
      case "pick":$("#files").click();break;
      case "close":b.closest("dialog")?.close();break;
      case "next":case "prev":
        play(previewList[(previewList.indexOf(playing) + (action === "next" ? 1 : -1) + previewList.length) % previewList.length]);break;
      case "guide":guide();break;
      case "copy":case "copyPath":
        await navigator.clipboard.writeText(action === "copy" ? metadata : folder);
        notify(action === "copy" ? "已复制元数据示例" : "已复制作品目录");break;
      case "tools":tools.showModal();break;
      case "automation":await openAutomation(b.dataset.start);break;
      case "dismissCompletion":
        completionHidden = true;
        renderTaskCompletion();
        break;
      case "completionResults":
        if (automationDialog.open) setAutoTab("today");
        else await openAutomation("today");
        break;
      case "viewResult": {
        const filename = tasks.find(t=>t.id===b.dataset.id)?.filename;
        if (!filename) break;
        if ((mode !== "daily" || !entries.some(t=>t.filename===filename)) && !await loadBoard("daily",true)) break;
        const item = entries.find(t=>t.filename===filename);
        if (!item) {notify("未找到这件作品，请刷新今日记录。",true); break}
        previewList = entries.slice();
        play(item);
        break;
      }
      case "daily":
        if (await loadBoard(b.classList.contains("today-pill") && mode === "daily" ? "live" : "daily",true)) {
          tools.close();automationDialog.close();
        }
        break;
      case "switch":
        if (await loadBoard(mode === "live" ? "demo" : "live",true)) {
          tools.close();notify(mode === "demo" ? "已切换到示例榜单" : "已切换到正式榜单");
        }
        break;
      case "refresh":
        if (await loadBoard(mode === "demo" ? "auto" : mode)) {
          if (pop.open) pop.close();
          notify("已同步 " + entries.length + " 件" + (mode === "demo" ? "示例作品" : "作品"));
        }
        break;
      case "retry":if (await flush()) notify("已保存");break;
      case "export":await download();break;
      case "stop":
        dialog("停止评测服务？",'<p>请确认其他评测页面也已保存。停止后，所有页面将暂时无法访问本机服务，定时任务也会暂停。</p>' +
          '<div class="split">' + button("close","取消") + button("confirmStop","停止服务","power","danger") + '</div>');break;
      case "confirmStop":await shutdown();break;
    }
  } catch (err) {
    notify(action?.startsWith("copy") ? "请选中文字后手动复制。" : err.message,true);
  }
});
loadBoard();
syncRuns();
