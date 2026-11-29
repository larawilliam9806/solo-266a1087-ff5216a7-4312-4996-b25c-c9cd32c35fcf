const $ = (id) => document.getElementById(id);

const els = {
  announcement: $("announcement"),
  badge: $("screen-badge"),
  source: $("meta-source"),
  age: $("meta-age"),
  etag: $("meta-etag"),
  bytes: $("meta-bytes"),
  error: $("screen-error"),
  read: $("btn-read"),
  verify: $("btn-verify"),
  log: $("log"),
  originText: $("origin-text"),
  originDelay: $("origin-delay"),
  delayLabel: $("delay-label"),
  originFail: $("origin-fail"),
  saveAnnouncement: $("btn-save-announcement"),
};

const st = {
  present: $("st-present"),
  age: $("st-age"),
  phase: $("st-phase"),
  inflight: $("st-inflight"),
  ttl: $("st-ttl"),
  hits: $("st-hits"),
  modes: $("st-modes"),
  retained: $("st-retained"),
};

// What this screen is currently showing. `etag` is sent with each verify so
// the proxy can answer with a patch rooted at exactly this draft.
const screen = {
  text: "",
  etag: null,
  bytes: null,
  epoch: 0, // bumped whenever the displayed draft changes
};

function setBadge(text, kind) {
  els.badge.textContent = text;
  els.badge.className = "screen-badge" + (kind ? " " + kind : "");
}

function showError(message) {
  els.error.textContent = message;
  els.error.hidden = false;
}

function clearError() {
  els.error.hidden = true;
  els.error.textContent = "";
}

function fmtAge(age) {
  if (age === null || age === undefined) return "—";
  return age.toFixed(1) + " 秒";
}

function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined) return "—";
  return bytes.toLocaleString("zh-CN") + " B";
}

function addLog(title, detail) {
  const li = document.createElement("li");
  const time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  li.innerHTML = `<span class="t">${time}</span><span><b></b>${detail ? " · " + detail : ""}</span>`;
  li.querySelector("b").textContent = title;
  els.log.prepend(li);
  while (els.log.children.length > 40) els.log.lastElementChild.remove();
}

async function requestJSON(url, options) {
  const res = await fetch(url, options);
  const length = Number(res.headers.get("content-length"));
  const received = Number.isFinite(length) && length > 0 ? length : null;
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    data = {};
  }
  return { ok: res.ok, status: res.status, data, received };
}

// Prefer the size actually received over the server's own accounting.
function receivedBytes(received, data) {
  if (received !== null && received !== undefined) return received;
  return data.response_bytes ?? null;
}

// Apply the proxy's patch format (copy/insert over Unicode code points).
// JavaScript string indices are UTF-16 units, so work on code point arrays to
// match the Python implementation exactly.
function applyPatch(base, ops) {
  const chars = Array.from(base);
  let out = "";
  for (const op of ops) {
    if (op.copy) {
      const [start, end] = op.copy;
      if (start < 0 || end < start || end > chars.length) {
        throw new Error("增量补丁越界");
      }
      out += chars.slice(start, end).join("");
    } else if (typeof op.insert === "string") {
      out += op.insert;
    } else {
      throw new Error("无法识别的增量操作");
    }
  }
  return out;
}

// Render an announcement payload. Returns false (and changes nothing) when a
// delta cannot be applied to the draft currently on screen.
function showPayload(data, received) {
  if (data.mode === "delta" && data.base_etag !== screen.etag) return false;
  let text;
  if (data.mode === "delta") {
    try {
      text = applyPatch(screen.text, data.patch);
    } catch (err) {
      return false;
    }
  } else if (typeof data.announcement === "string") {
    text = data.announcement;
  } else {
    return false;
  }
  // Applying the same draft again (e.g. source unchanged) is not a change.
  const changed = data.etag !== screen.etag || text !== screen.text;
  screen.text = text;
  screen.etag = data.etag ?? null;
  screen.bytes = received ?? data.response_bytes ?? null;
  if (changed) screen.epoch += 1;
  els.announcement.textContent = screen.text;
  els.etag.textContent = screen.etag || "—";
  els.bytes.textContent = fmtBytes(screen.bytes);
  return true;
}

function renderRead(data, received) {
  if (!showPayload(data, received)) {
    setBadge("读取结果无法还原 · 请重试", "error");
    return;
  }
  const stale = data.stale === true || data.result === "stale";
  if (stale) {
    setBadge("旧公告 · 已过期，正在后台核验", "stale");
  } else if (data.result === "cache") {
    setBadge("缓存副本 · 仍在期限内", "fresh");
  } else {
    setBadge("刚刚回源确认", "fresh");
  }
  els.source.textContent = stale ? "缓存（回源中）" : "缓存（已确认）";
  els.age.textContent = fmtAge(data.age_seconds);
}

// A delta that cannot be applied means the screen moved on while the request
// was in flight: keep the current picture and ask for a fresh verification.
function handleStaleDelta() {
  setBadge("画面已更换 · 请重新核验", "notice");
  showError("核验结果基于另一份旧稿，屏幕已保留当前画面。请重新核验以取得当前稿的增量。");
  addLog("增量未应用", "画面已更换，保留当前公告");
}

async function doRead() {
  els.read.disabled = true;
  clearError();
  const started = performance.now();
  const epoch = screen.epoch;
  try {
    const { ok, status, data, received } = await requestJSON("/announcement");
    const elapsed = ((performance.now() - started) / 1000).toFixed(1);
    if (!ok) {
      setBadge("读取失败", "error");
      showError(
        data.error === "origin_unavailable"
          ? data.has_copy
            ? `源站未应答，旧公告已超过可展示期限（等待 ${elapsed} 秒后失败）。屏幕保留已有公告。`
            : `源站未应答，且本地没有可用副本（等待 ${elapsed} 秒后失败）。`
          : `读取失败（HTTP ${status}）。`
      );
      addLog("试读失败", `${elapsed} 秒`);
    } else if (epoch !== screen.epoch) {
      // A verification landed while this read was in flight; keep that newer
      // picture instead of rolling the screen back to this cached draft.
      addLog("试读结果已忽略", "画面已被更新的核验结果替换");
    } else {
      renderRead(data, received);
      addLog(
        "试读",
        `${elapsed} 秒 · ${data.result} · ${fmtBytes(receivedBytes(received, data))}`
      );
    }
  } catch (err) {
    setBadge("读取失败", "error");
    showError("网络错误：" + err.message + "。屏幕保留已有公告。");
    addLog("试读失败", "网络错误");
  } finally {
    els.read.disabled = false;
    refreshState();
  }
}

async function doVerify() {
  els.verify.disabled = true;
  clearError();
  setBadge("正在向源站核验…", "");
  const started = performance.now();
  const baseEtag = screen.etag;
  try {
    const query = baseEtag ? "?base_etag=" + encodeURIComponent(baseEtag) : "";
    const { ok, status, data, received } = await requestJSON("/verify" + query);
    const elapsed = ((performance.now() - started) / 1000).toFixed(1);
    if (!ok) {
      setBadge("核验失败", "error");
      showError(
        data.error === "origin_unavailable"
          ? `源站未应答，核验失败（已等待 ${elapsed} 秒）。缓存期限保持不变，屏幕保留已有公告。`
          : `核验失败（HTTP ${status}）。屏幕保留已有公告。`
      );
      addLog("核验失败", `${elapsed} 秒`);
    } else if (!showPayload(data, received)) {
      // The screen switched to another draft while this verify was waiting for
      // the origin, so the patch no longer starts from the current picture.
      handleStaleDelta();
    } else {
      setBadge(
        data.result === "not-modified" ? "源站未变化 · 重新计时" : "已更新公告",
        "fresh"
      );
      els.source.textContent = data.mode === "delta" ? "源站已确认（增量）" : "源站已确认（全文）";
      els.age.textContent = fmtAge(data.age_seconds);
      addLog(
        "核验成功",
        `${elapsed} 秒 · ${data.result} · ${data.mode === "delta" ? "增量" : "全文"} · ${fmtBytes(
          receivedBytes(received, data)
        )}`
      );
    }
  } catch (err) {
    setBadge("核验失败", "error");
    showError("网络错误：" + err.message + "。屏幕保留已有公告。");
    addLog("核验失败", "网络错误");
  } finally {
    els.verify.disabled = false;
    refreshState();
  }
}

function renderState(data) {
  const cache = data.cache || {};
  const origin = data.origin || {};

  st.present.textContent = cache.present ? "有" : "无";
  st.age.textContent = fmtAge(cache.age_seconds);

  let phase = "无缓存";
  if (cache.present) {
    if (cache.fresh) phase = `未满 ${cache.soft_ttl} 秒 · 直接使用`;
    else if (cache.usable_stale)
      phase = `${cache.soft_ttl}–${cache.hard_ttl} 秒 · 可先展示旧公告`;
    else phase = `超过 ${cache.hard_ttl} 秒 · 必须回源`;
  }
  st.phase.textContent = phase;
  st.inflight.textContent = cache.revalidating ? "是" : "否";
  st.ttl.textContent = `${cache.soft_ttl ?? "?"} 秒 / ${cache.hard_ttl ?? "?"} 秒`;
  st.hits.textContent = `${cache.origin_hits ?? 0} / ${cache.not_modified ?? 0}`;
  st.modes.textContent = `${cache.delta_responses ?? 0} / ${cache.full_responses ?? 0}`;
  st.retained.textContent = `${cache.retained_old_drafts ?? 0} 份（最多 2 份）`;

  if (origin && !origin.error) {
    if (document.activeElement !== els.originText) {
      els.originText.value = origin.announcement ?? "";
    }
    els.originDelay.value = origin.delay ?? 0;
    els.delayLabel.textContent = `${Number(origin.delay ?? 0).toFixed(1)} 秒`;
    els.originFail.checked = !!origin.fail;
  }
}

async function refreshState() {
  try {
    const { ok, data } = await requestJSON("/api/state");
    if (ok) renderState(data);
  } catch (_) {
    /* state is advisory only */
  }
}

async function saveAnnouncement() {
  const text = els.originText.value.trim();
  if (!text) return;
  const { ok, data } = await requestJSON("/api/origin/announcement", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ announcement: text }),
  });
  if (ok) {
    addLog("源站发布新公告", text.slice(0, 24));
    els.originText.value = data.announcement;
    refreshState();
  } else {
    addLog("发布失败", data.error || "未知错误");
  }
}

function delayChanged() {
  const delay = Number(els.originDelay.value);
  els.delayLabel.textContent = `${delay.toFixed(1)} 秒`;
  requestJSON("/api/origin/delay", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ delay }),
  }).then(({ ok }) => {
    if (ok) addLog("源站延迟", `${delay.toFixed(1)} 秒`);
  });
}

function failChanged() {
  const fail = els.originFail.checked;
  requestJSON("/api/origin/fail", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ fail }),
  }).then(({ ok }) => {
    if (ok) addLog(fail ? "源站切换为故障" : "源站恢复正常");
    refreshState();
  });
}

els.read.addEventListener("click", doRead);
els.verify.addEventListener("click", doVerify);
els.saveAnnouncement.addEventListener("click", saveAnnouncement);
els.originDelay.addEventListener("input", delayChanged);
els.originFail.addEventListener("change", failChanged);

refreshState();
setInterval(refreshState, 1000);
doRead();
