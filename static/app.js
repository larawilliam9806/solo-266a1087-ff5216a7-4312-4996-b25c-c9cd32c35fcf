const $ = (id) => document.getElementById(id);

const els = {
  announcement: $("announcement"),
  badge: $("screen-badge"),
  source: $("meta-source"),
  age: $("meta-age"),
  etag: $("meta-etag"),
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

function addLog(title, detail) {
  const li = document.createElement("li");
  const time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  li.innerHTML = `<span class="t">${time}</span><span><b></b>${detail ? " · " + detail : ""}</span>`;
  li.querySelector("b").textContent = title;
  els.log.prepend(li);
  while (els.log.children.length > 40) els.log.lastElementChild.remove();
}

function ageClass(age) {
  if (age === null || age === undefined) return "";
  return age < 5 ? "fresh" : "stale";
}

async function requestJSON(url, options) {
  const res = await fetch(url, options);
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    data = {};
  }
  return { ok: res.ok, status: res.status, data };
}

function renderRead(data) {
  els.announcement.textContent = data.announcement;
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
  els.etag.textContent = data.etag || "—";
}

async function doRead() {
  els.read.disabled = true;
  clearError();
  const started = performance.now();
  try {
    const { ok, status, data } = await requestJSON("/announcement");
    const elapsed = ((performance.now() - started) / 1000).toFixed(1);
    if (!ok) {
      setBadge("读取失败", "error");
      showError(
        data.error === "origin_unavailable"
          ? data.has_copy
            ? `源站未应答，旧公告已超过可展示期限（等待 ${elapsed} 秒后失败）。`
            : `源站未应答，且本地没有可用副本（等待 ${elapsed} 秒后失败）。`
          : `读取失败（HTTP ${status}）。`
      );
      addLog("试读失败", `${elapsed} 秒`);
    } else {
      renderRead(data);
      addLog("试读", `${elapsed} 秒 · ${data.result}`);
    }
  } catch (err) {
    setBadge("读取失败", "error");
    showError("网络错误：" + err.message);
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
  try {
    const { ok, status, data } = await requestJSON("/verify");
    const elapsed = ((performance.now() - started) / 1000).toFixed(1);
    if (!ok) {
      setBadge("核验失败", "error");
      showError(
        data.error === "origin_unavailable"
          ? `源站未应答，核验失败（已等待 ${elapsed} 秒）。缓存期限保持不变。`
          : `核验失败（HTTP ${status}）。`
      );
      addLog("核验失败", `${elapsed} 秒`);
    } else {
      els.announcement.textContent = data.announcement;
      setBadge(
        data.result === "not-modified" ? "源站未变化 · 重新计时" : "已更新公告",
        "fresh"
      );
      els.source.textContent = "源站已确认";
      els.age.textContent = fmtAge(data.age_seconds);
      els.etag.textContent = data.etag || "—";
      addLog("核验成功", `${elapsed} 秒 · ${data.result}`);
    }
  } catch (err) {
    setBadge("核验失败", "error");
    showError("网络错误：" + err.message);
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
