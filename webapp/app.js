const tg = window.Telegram ? window.Telegram.WebApp : null;
if (tg) {
  try {
    tg.ready();
    tg.expand();
    tg.setHeaderColor("#0b0f17");
    tg.setBackgroundColor("#0b0f17");
    if (typeof tg.disableVerticalSwipes === "function") tg.disableVerticalSwipes();
  } catch {}
}

const state = {
  nav: "catalog",
  prevNav: "catalog",
  tab: "all",
  mod: "",
  search: "",
  modsLoaded: false,
  favSub: "fav",
  toolsLoaded: false,
  currentTool: "crash",
  lastUiniLine: "",
  lastUiniCmd: "",
  currentServerId: null,
  currentDetail: null,
  currentRadars: [],
  detailTab: "overview",
  playersLoadedFor: null,
  quickMaps: [],
  ticketTopic: "unban",
  gwDays: 7,
  lastCrashPlugin: "",
  profileData: null,
  proCryptoInv: null,
  promoData: null,
  promoSelectedPack: null,
  promoCrypto: null,
  vipBuyProduct: null,
  actionPlayerName: "",
  replyTicketId: null,
  chart: null,
  user: tg?.initDataUnsafe?.user || null
};

function haptic(type = "light") {
  try { tg?.HapticFeedback?.impactOccurred(type); } catch {}
}

function esc(str) {
  const map = {
    "&": "\x26amp;",
    "<": "\x26lt;",
    ">": "\x26gt;",
    '"': "\x26quot;",
    "'": "\x26#39;"
  };
  return String(str ?? "").replace(/[&<>"']/g, s => map[s]);
}

function askConfirm(message, onYes) {
  if (tg && typeof tg.showConfirm === "function") {
    tg.showConfirm(message, ok => { if (ok) onYes(); });
  } else if (window.confirm(message)) {
    onYes();
  }
}

function openTgInvoice(url, onPaid) {
  if (tg && typeof tg.openInvoice === "function") {
    tg.openInvoice(url, status => {
      if (status === "paid") {
        haptic("heavy");
        showToast("🎉 Оплата прошла успешно!");
        if (onPaid) onPaid();
      } else if (status === "cancelled") {
        showToast("Оплата отменена");
      } else if (status === "failed") {
        showToast("Ошибка оплаты");
      }
    });
  } else {
    window.open(url, "_blank");
  }
}

function openExternalLink(url) {
  if (tg && url.startsWith("https://t.me/") && typeof tg.openTelegramLink === "function") {
    tg.openTelegramLink(url);
  } else if (tg && typeof tg.openLink === "function") {
    tg.openLink(url);
  } else {
    window.open(url, "_blank");
  }
}

function cleanMapSlug(mapName) {
  return String(mapName || "").trim().toLowerCase().replace(/[^a-z0-9_\-]/g, "");
}

function mapImgFallback(img, slug) {
  const step = Number(img.dataset.step || "0");
  if (step === 0 && slug) {
    img.dataset.step = "1";
    img.src = `https://image.gametracker.com/images/maps/160x120/cs/${encodeURIComponent(slug)}.jpg`;
  } else {
    img.style.display = "none";
  }
}

function mapThumbHtml(mapName) {
  const slug = cleanMapSlug(mapName);
  const shortLbl = slug ? slug.replace(/^(de_|cs_|awp_|aim_|zm_|fy_)/, "").slice(0, 8) : "CS 1.6";
  const imgTag = slug
    ? `<img src="/static/maps/${encodeURIComponent(slug)}.jpg" data-step="0" loading="lazy" onerror="mapImgFallback(this, '${slug}')" alt="" />`
    : "";
  return `
    <div class="map-thumb">
      ${imgTag}
      <span class="map-thumb-fallback">${esc(shortLbl)}</span>
    </div>
  `;
}

function formatDuration(sec) {
  const s = Math.max(0, Number(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h > 0 ? `${h}ч ${m}м` : `${m} мин`;
}

let toastTimer = null;
function showToast(text) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}

async function api(url, opts = {}) {
  const isForm = opts.body instanceof FormData;
  const headers = Object.assign(
    isForm
      ? { "X-Telegram-Init-Data": tg?.initData || "" }
      : { "Content-Type": "application/json", "X-Telegram-Init-Data": tg?.initData || "" },
    opts.headers || {}
  );
  const res = await fetch(url, { ...opts, headers });
  return res.json();
}

function copyText(text, toastMsg = "") {
  const msg = toastMsg || `Скопировано: ${text}`;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => {
      haptic("medium");
      showToast(msg);
    }).catch(() => fallbackCopy(text, msg));
  } else {
    fallbackCopy(text, msg);
  }
}

function copyConnect(ip, port, ev) {
  if (ev) ev.stopPropagation();
  copyText(`connect ${ip}:${port}`);
}

function fallbackCopy(text, msg) {
  const ta = document.createElement("textarea");
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand("copy");
  ta.remove();
  haptic("medium");
  showToast(msg || `Скопировано: ${text}`);
}

function closeModal(id) {
  document.getElementById(id)?.classList.remove("open");
}

function badgeHtml(s) {
  if (s.is_top) return `<span class="badge b-top">🥇 ТОП #${s.top_slot}</span>`;
  if (s.is_boost) return `<span class="badge b-boost">🚀 Буст #${s.boost_pos} (${s.boost_rounds}кр)</span>`;
  if (s.is_vip) return `<span class="badge b-vip">💎 VIP</span>`;
  return `<span class="badge b-std">${esc(s.mod_type || "Public")}</span>`;
}

function serverCardHtml(s) {
  const cls = s.is_top ? "is-top" : (s.is_boost ? "is-boost" : (s.is_vip ? "is-vip" : ""));
  const on = Boolean(s.is_online);
  return `
    <div class="card clickable ${cls}" onclick="openServer(${s.id})">
      <div class="srv-head">
        ${badgeHtml(s)}
        <span class="status ${on ? "on" : "off"}">
          <span class="status-dot"></span>${on ? "Онлайн" : "Оффлайн"}
        </span>
      </div>
      <div class="srv-body">
        ${mapThumbHtml(s.last_map)}
        <div class="srv-info">
          <div class="srv-name">${esc(s.name)}</div>
          <div class="srv-meta">
            <span>🗺 <code>${esc(s.last_map || "—")}</code></span>
            <span>👍 ${s.votes_total || 0}</span>
            ${s.is_favorite ? "<span>⭐</span>" : ""}
          </div>
        </div>
        <div class="slots-ring ${on ? "" : "off"}">
          ${s.last_players}/${s.last_max_players}
          <span>игроков</span>
        </div>
      </div>
      <div class="srv-foot">
        <span class="ip-text">${esc(s.ip)}:${s.port}</span>
        <button class="btn btn-primary" onclick="copyConnect('${esc(s.ip)}', ${s.port}, event)">Подключиться</button>
      </div>
    </div>
  `;
}

// ==============================================================================
// НАВИГАЦИЯ
// ==============================================================================

function hideAllViews() {
  ["viewCatalog", "viewFavs", "viewMy", "viewTools", "viewProfile", "viewAdmin", "viewDetail"].forEach(id => {
    document.getElementById(id)?.classList.add("hidden");
  });
}

function switchNav(name) {
  haptic("light");
  state.nav = name;
  state.currentServerId = null;
  if (tg?.BackButton) tg.BackButton.hide();

  document.querySelectorAll(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.view === name));
  hideAllViews();
  const map = { catalog: "viewCatalog", favs: "viewFavs", my: "viewMy", tools: "viewTools", profile: "viewProfile" };
  document.getElementById(map[name] || "viewCatalog")?.classList.remove("hidden");

  if (name === "catalog") loadCatalog();
  if (name === "favs") switchFavSub(state.favSub || "fav");
  if (name === "my") loadMyServers();
  if (name === "tools") initTools();
  if (name === "profile") loadProfile();
}

// ==============================================================================
// 1. КАТАЛОГ И «КУДА ЗАЙТИ?»
// ==============================================================================

async function loadCatalog() {
  const list = document.getElementById("catalogList");
  list.innerHTML = `<div class="empty">Загружаю серверы...</div>`;
  const q = new URLSearchParams({ tab: state.tab, mod: state.mod, search: state.search, page: "1" });
  try {
    const data = await api(`/api/catalog?${q}`);
    if (!data.ok) { list.innerHTML = `<div class="empty">Ошибка загрузки</div>`; return; }

    document.getElementById("topStats").textContent =
      `Серверов: ${data.stats.public_cnt} · ТОП: ${data.stats.top_cnt}/${data.stats.top_max}`;

    if (!state.modsLoaded && data.mods) {
      state.modsLoaded = true;
      const mc = document.getElementById("modChips");
      mc.innerHTML = `<button class="chip mod-chip active" data-mod="">Все моды</button>` +
        data.mods.map(m => `<button class="chip mod-chip" data-mod="${esc(m)}">${esc(m)}</button>`).join("");
      mc.querySelectorAll(".mod-chip").forEach(btn => {
        btn.onclick = () => {
          haptic("light");
          state.mod = btn.dataset.mod;
          mc.querySelectorAll(".mod-chip").forEach(x => x.classList.toggle("active", x === btn));
          loadCatalog();
        };
      });
    }

    if (!data.items.length) {
      list.innerHTML = `<div class="empty">Серверов по этим фильтрам пока нет.</div>`;
      return;
    }
    list.innerHTML = data.items.map(serverCardHtml).join("");
  } catch {
    list.innerHTML = `<div class="empty">Нет связи с сервером бота.</div>`;
  }
}

async function openRandomServer() {
  haptic("medium");
  showToast("Ищу живой сервер...");
  try {
    const q = state.mod ? `?mod=${encodeURIComponent(state.mod)}` : "";
    const res = await api(`/api/random-server${q}`);
    if (res.ok && res.server_id) openServer(res.server_id);
    else showToast(res.error || "Подходящих онлайн-серверов сейчас нет");
  } catch {
    showToast("Ошибка подбора сервера");
  }
}

// ==============================================================================
// 2. ИЗБРАННОЕ И МОИ РАДАРЫ
// ==============================================================================

function switchFavSub(sub) {
  haptic("light");
  state.favSub = sub;
  document.getElementById("favSubFav")?.classList.toggle("active", sub === "fav");
  document.getElementById("favSubRad")?.classList.toggle("active", sub === "rad");
  document.getElementById("favList")?.classList.toggle("hidden", sub !== "fav");
  document.getElementById("radarGlobalList")?.classList.toggle("hidden", sub !== "rad");

  if (sub === "fav") loadFavorites();
  else loadAllRadars();
}

async function loadFavorites() {
  const box = document.getElementById("favList");
  box.innerHTML = `<div class="empty">Загружаю избранное...</div>`;
  try {
    const data = await api("/api/favorites");
    if (!data.ok) { box.innerHTML = `<div class="empty">${esc(data.error || "Откройте приложение внутри Telegram")}</div>`; return; }
    if (!data.items.length) {
      box.innerHTML = `<div class="empty">Список избранного пуст.<br>Откройте любой сервер и нажмите «⭐ Избр.».</div>`;
      return;
    }
    box.innerHTML = data.items.map(s => serverCardHtml({ ...s, is_favorite: true })).join("");
  } catch {
    box.innerHTML = `<div class="empty">Ошибка загрузки избранного.</div>`;
  }
}

async function loadAllRadars() {
  const box = document.getElementById("radarGlobalList");
  box.innerHTML = `<div class="empty">Загружаю радары...</div>`;
  try {
    const data = await api("/api/radars");
    if (!data.ok) { box.innerHTML = `<div class="empty">${esc(data.error || "Откройте приложение внутри Telegram")}</div>`; return; }
    if (!data.items.length) {
      box.innerHTML = `<div class="empty">Активных радаров нет.<br>Откройте любой сервер и нажмите «🔔 Радар».</div>`;
      return;
    }
    box.innerHTML = data.items.map(r => {
      const cond = r.alert_type === "players"
        ? `Онлайн ≥ <b>${esc(r.target_value)}</b> игроков`
        : `Карта <code>${esc(r.target_value)}</code>`;
      return `
        <div class="card">
          <div class="srv-head" style="margin-bottom:6px;">
            <span class="badge b-vip">${r.alert_type === "players" ? "👥 По онлайну" : "🗺 По карте"}</span>
            <button class="btn btn-sm btn-danger" onclick="deleteRadar(${r.id}, false)">🗑 Удалить</button>
          </div>
          <div style="font-size:15px; font-weight:800; margin-bottom:4px; cursor:pointer;" onclick="openServer(${r.server_id})">${esc(r.server_name)}</div>
          <div style="font-size:12px; color:var(--muted);">Условие: ${cond}</div>
        </div>
      `;
    }).join("");
  } catch {
    box.innerHTML = `<div class="empty">Ошибка загрузки радаров.</div>`;
  }
}

async function deleteRadar(radarId, fromModal = false) {
  haptic("medium");
  try {
    const res = await api(`/api/radars/${radarId}`, { method: "DELETE" });
    if (res.ok) {
      showToast("Радар удалён");
      if (fromModal && state.currentServerId) await refreshServerRadars(state.currentServerId);
      else loadAllRadars();
    } else {
      showToast(res.error || "Ошибка удаления");
    }
  } catch {
    showToast("Ошибка сети");
  }
}

// ==============================================================================
// 3. МОИ СЕРВЕРЫ + ДОБАВЛЕНИЕ СЕРВЕРА
// ==============================================================================

async function loadMyServers() {
  const box = document.getElementById("myList");
  box.innerHTML = `<div class="empty">Загружаю ваши серверы...</div>`;
  try {
    const data = await api("/api/my-servers");
    if (!data.ok) {
      box.innerHTML = `<div class="empty">${esc(data.error || "Откройте приложение внутри Telegram.")}</div>`;
      return;
    }
    const titleEl = document.getElementById("myServersTitle");
    if (titleEl && data.limit) {
      titleEl.textContent = `Мои серверы (${data.owned_count}/${data.limit})`;
    }
    if (!data.servers.length) {
      box.innerHTML = `
        <div class="empty">
          У вас пока нет добавленных серверов.<br><br>
          <button class="btn btn-primary" onclick="openAddServerModal()">➕ Добавить первый сервер</button>
        </div>`;
      return;
    }
    box.innerHTML = data.servers.map(s => `
      <div class="card clickable" onclick="openServer(${s.id})">
        <div class="srv-head">
          <span class="badge ${s.role === "owner" ? "b-top" : "b-vip"}">${s.role === "owner" ? "👑 Владелец" : "🤝 Помощник"}</span>
          <span class="status ${s.is_online ? "on" : "off"}">
            <span class="status-dot"></span>${s.in_maintenance ? "🔧 Техработы" : (s.is_online ? "Онлайн" : "Оффлайн")}
          </span>
        </div>
        <div class="srv-body">
          ${mapThumbHtml(s.last_map)}
          <div class="srv-info">
            <div class="srv-name">${esc(s.name)}</div>
            <div class="srv-meta">
              <span>🗺 <code>${esc(s.last_map)}</code></span>
              <span>${s.has_rcon ? "🔑 RCON" : "🔒 Без RCON"}</span>
            </div>
          </div>
          <div class="slots-ring ${s.is_online ? "" : "off"}">${s.last_players}/${s.last_max_players}<span>игроков</span></div>
        </div>
      </div>
    `).join("");
  } catch {
    box.innerHTML = `<div class="empty">Ошибка загрузки списка.</div>`;
  }
}

function openAddServerModal() {
  haptic("light");
  document.getElementById("newSrvName").value = "";
  document.getElementById("newSrvAddr").value = "";
  document.getElementById("addServerModal").classList.add("open");
}

async function submitAddServer() {
  const name = document.getElementById("newSrvName").value.trim();
  const address = document.getElementById("newSrvAddr").value.trim();
  if (!name || !address) { showToast("Заполните название и IP:PORT"); return; }
  const btn = document.getElementById("addSrvSubmitBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api("/api/servers", { method: "POST", body: JSON.stringify({ name, address }) });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      closeModal("addServerModal");
      if (res.server_id) openServer(res.server_id, "manage");
      else loadMyServers();
    }
  } catch {
    showToast("Ошибка добавления сервера");
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ==============================================================================
// 4. АВТОНОМНЫЕ УТИЛИТЫ (КРАШИ, FASTDL, ЧЕКЕР IP, USERS.INI)
// ==============================================================================

async function initTools() {
  if (state.toolsLoaded) return;
  try {
    const res = await api("/api/tools/meta");
    if (!res.ok) return;
    state.toolsLoaded = true;
    const limEl = document.getElementById("fastdlLimitMb");
    if (limEl && res.max_fastdl_mb) limEl.textContent = res.max_fastdl_mb;
    const sel = document.getElementById("uiniPresetSelect");
    if (sel && res.presets) {
      sel.innerHTML = res.presets.map(p =>
        `<option value="${esc(p.code)}">${esc(p.label)} (${esc(p.flags)})</option>`
      ).join("");
    }
  } catch {}
}

function switchTool(toolName) {
  haptic("light");
  state.currentTool = toolName;
  document.querySelectorAll("#toolSwitcher .btn-topic").forEach(b => {
    b.classList.toggle("active", b.dataset.tool === toolName);
  });
  document.getElementById("toolPanelCrash")?.classList.toggle("hidden", toolName !== "crash");
  document.getElementById("toolPanelFastdl")?.classList.toggle("hidden", toolName !== "fastdl");
  document.getElementById("toolPanelCheck")?.classList.toggle("hidden", toolName !== "check");
  document.getElementById("toolPanelUini")?.classList.toggle("hidden", toolName !== "uini");
}

async function runToolCrash() {
  const fileInp = document.getElementById("crashFileInput");
  const txtInp = document.getElementById("crashTextInput");
  const file = fileInp?.files?.[0] || null;
  const text = (txtInp?.value || "").trim();
  if (!file && text.length < 5) { showToast("Выберите файл или вставьте текст ошибки"); return; }

  const btn = document.getElementById("crashSubmitBtn");
  const box = document.getElementById("crashResultBox");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ ИИ анализирует ошибку..."; }
  haptic("medium");
  try {
    let res;
    if (file) {
      const fd = new FormData();
      fd.append("file", file);
      if (text) fd.append("text", text);
      res = await api("/api/tools/crash", { method: "POST", body: fd });
    } else {
      res = await api("/api/tools/crash", { method: "POST", body: JSON.stringify({ text }) });
    }
    if (!res.ok) { showToast(res.error || "Ошибка анализа"); return; }
    if (box) {
      const badge = res.used_ai ? `<span class="badge b-vip">🤖 ИИ-разбор</span>` : `<span class="badge b-std">📘 База AMXX</span>`;
      box.classList.remove("hidden");
      box.innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
          <span style="font-size:13px;">🧩 Плагин: <code>${esc(res.plugin_name || "не определён")}</code></span>
          ${badge}
        </div>
        <div style="font-size:12px; color:#cbd5e1; margin-bottom:6px;">📌 ${esc(res.summary)}</div>
        <pre class="console-out" style="margin-top:0;">${esc(res.advice)}</pre>
      `;
    }
  } catch {
    showToast("Ошибка соединения");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🔎 Проанализировать (ИИ)"; }
  }
}

async function runToolFastdl() {
  const fileInp = document.getElementById("fastdlFileInput");
  const file = fileInp?.files?.[0] || null;
  if (!file) { showToast("Сначала выберите файл"); return; }

  const btn = document.getElementById("fastdlSubmitBtn");
  const box = document.getElementById("fastdlResultBox");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Сжимаю и отправляю..."; }
  haptic("medium");
  try {
    const fd = new FormData();
    fd.append("file", file);
    const res = await api("/api/tools/fastdl", { method: "POST", body: fd });
    if (!res.ok) { showToast(res.error || "Ошибка сжатия"); return; }
    showToast(res.message || "Готово!");
    if (fileInp) fileInp.value = "";
    if (box) {
      box.classList.remove("hidden");
      box.innerHTML = `
        <div style="font-size:13px; color:var(--green); font-weight:700; margin-bottom:6px;">✅ ${esc(res.message || "Файл отправлен в чат бота")}</div>
        <pre class="console-out" style="margin-top:0;">${esc(res.report || "")}</pre>
      `;
    }
  } catch {
    showToast("Ошибка загрузки файла");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "⚡ Сжать и отправить в чат"; }
  }
}

async function runToolCheckIp() {
  const inp = document.getElementById("checkIpInput");
  const address = (inp?.value || "").trim();
  if (!address) { showToast("Введите IP:PORT"); return; }

  const btn = document.getElementById("checkIpSubmitBtn");
  const box = document.getElementById("checkIpResultBox");
  if (btn) { btn.disabled = true; btn.textContent = "⏳"; }
  haptic("medium");
  try {
    const res = await api("/api/tools/check-ip", { method: "POST", body: JSON.stringify({ address }) });
    if (!res.ok) { showToast(res.error || "Ошибка проверки"); return; }
    if (!box) return;
    box.classList.remove("hidden");
    if (!res.online) {
      box.innerHTML = `<div style="font-size:13px; color:var(--red); font-weight:700;">🔴 ${esc(res.ip)}:${res.port} не отвечает по A2S.</div>`;
      return;
    }
    const pl = res.players || [];
    const plHtml = pl.length
      ? `<div style="margin-top:10px;">
           <div class="player-row player-head">
             <span>#</span><span>Игрок</span><span style="text-align:center;">Фраги</span><span style="text-align:right;">Время</span>
           </div>
           ${pl.map((p, idx) => `
             <div class="player-row">
               <span class="p-rank ${idx === 0 ? "top1" : (idx === 1 ? "top2" : (idx === 2 ? "top3" : ""))}">${idx + 1}</span>
               <span class="p-name">${esc(p.name)}</span>
               <span class="p-score">${Number(p.score || 0)}</span>
               <span class="p-time">${formatDuration(p.duration)}</span>
             </div>
           `).join("")}
         </div>`
      : `<div style="font-size:12px; color:var(--muted); margin-top:8px;">Игроков нет или список скрыт.</div>`;

    box.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
        <span style="font-size:14px; font-weight:800;">🟢 ${esc(res.name)}</span>
        <button class="btn btn-sm btn-primary" onclick="copyConnect('${esc(res.ip)}', ${res.port})">🔗 IP</button>
      </div>
      <div style="font-size:12px; color:var(--muted);">
        🗺 <code>${esc(res.map)}</code> · 👥 Живых: <b style="color:var(--text)">${res.human_players}/${res.max_players}</b>${res.bots ? ` (ботов: ${res.bots})` : ""}
      </div>
      ${plHtml}
    `;
  } catch {
    showToast("Ошибка соединения");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Проверить"; }
  }
}

async function runToolUsersIni() {
  const preset_code = document.getElementById("uiniPresetSelect")?.value || "";
  const auth = (document.getElementById("uiniAuthInput")?.value || "").trim();
  if (!auth) { showToast("Введите SteamID или Ник"); return; }

  const btn = document.getElementById("uiniSubmitBtn");
  const box = document.getElementById("uiniResultBox");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api("/api/tools/users-ini", { method: "POST", body: JSON.stringify({ preset_code, auth }) });
    if (!res.ok) { showToast(res.error || "Ошибка генерации"); return; }
    state.lastUiniLine = res.line || "";
    state.lastUiniCmd = res.player_cmd || "";
    if (!box) return;
    box.classList.remove("hidden");

    const cmdBlock = res.player_cmd
      ? `<div style="font-size:12px; color:var(--muted); margin-top:10px;">${esc(res.player_hint)}</div>
         <pre class="console-out" style="margin-top:4px;">${esc(res.player_cmd)}</pre>
         <button class="btn btn-cyan" style="width:100%; margin-top:8px;" onclick="copyText(state.lastUiniCmd, 'Команда для игрока скопирована!')">📋 Копировать setinfo для игрока</button>`
      : `<div style="font-size:12px; color:var(--green); margin-top:10px;">${esc(res.player_hint)}</div>`;

    box.innerHTML = `
      <div class="sub-label">Строка для users.ini</div>
      <pre class="console-out" style="margin-top:0;">${esc(res.line)}</pre>
      <button class="btn btn-primary" style="width:100%; margin-top:8px;" onclick="copyText(state.lastUiniLine, 'Строка users.ini скопирована!')">📋 Копировать строку users.ini</button>
      ${cmdBlock}
    `;
  } catch {
    showToast("Ошибка соединения");
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ==============================================================================
// 5. ПРОФИЛЬ, ТИХИЕ ЧАСЫ, ПОДПИСКА PRO И АДМИН-ПАНЕЛЬ БОТА
// ==============================================================================

async function loadProfile() {
  const u = state.user;
  document.getElementById("profileBody").innerHTML = u
    ? `<div>👤 <b>${esc(u.first_name)} ${esc(u.last_name || "")}</b></div>
       <div style="color:var(--muted);">Telegram ID: <code>${u.id}</code>${u.username ? ` · @${esc(u.username)}` : ""}</div>`
    : `<div style="color:var(--muted);">Откройте Mini App через Telegram, чтобы отобразился ваш профиль и настройки.</div>`;

  try {
    const d = await api("/api/profile");
    if (!d.ok) return;
    state.profileData = d;

    document.getElementById("profileAdminCard")?.classList.toggle("hidden", !d.is_admin);
    document.getElementById("profileSettingsCard")?.classList.remove("hidden");
    document.getElementById("profileSettingsBox").innerHTML = `
      <div class="toggle-row">
        <div>
          <div>🌙 Тихие часы (${esc(d.quiet_range)})</div>
          <div style="font-size:11px; color:var(--muted);">Не беспокоить ночью</div>
        </div>
        <label class="switch">
          <input type="checkbox" ${d.quiet_hours ? "checked" : ""} onchange="toggleProfileSetting('quiet_hours')" />
          <span class="slider"></span>
        </label>
      </div>
      <div class="toggle-row">
        <div>
          <div>📉 Тревоги обвала онлайна</div>
          <div style="font-size:11px; color:var(--muted);">Резкий выход игроков с сервера</div>
        </div>
        <label class="switch">
          <input type="checkbox" ${d.drop_alerts ? "checked" : ""} onchange="toggleProfileSetting('drop_alerts')" />
          <span class="slider"></span>
        </label>
      </div>
    `;

    document.getElementById("profileProCard")?.classList.remove("hidden");
    const badge = document.getElementById("proStatusBadge");
    if (badge) {
      badge.className = `badge ${d.is_pro ? "b-top" : "b-std"}`;
      badge.textContent = d.is_pro ? `PRO до ${d.pro_until}` : "Free";
    }

    const p = d.pro;
    const pay = d.payments;
    const lim = d.limits;
    document.getElementById("profileProBox").innerHTML = `
      <p class="modal-hint" style="margin-bottom:10px;">
        Все инструменты бесплатны. PRO расширяет лимиты до <b>${lim.pro_servers} серверов</b> (вместо ${lim.free_servers}) и FastDL-файлов до <b>${lim.pro_mb} МБ</b> (вместо ${lim.free_mb} МБ).
      </p>
      <div style="display:flex; flex-direction:column; gap:8px;">
        <button class="btn btn-primary" onclick="payProStars()">⭐ Telegram Stars — ${p.stars} ⭐ (${p.days} дн.)</button>
        ${pay.sbp_enabled ? `<button class="btn btn-cyan" onclick="toggleProSbp()">💳 СБП — ${p.rub} ₽ (${p.days} дн.)</button>` : ""}
        ${pay.crypto_enabled ? `<button class="btn" onclick="payProCrypto()">🪙 CryptoBot — ${p.usd} USDT</button>` : ""}
      </div>
      <div id="proSbpBox" class="hidden" style="margin-top:12px; padding-top:12px; border-top:1px solid var(--border);">
        <div style="font-size:12px; line-height:1.5; margin-bottom:10px;">
          • Сумма: <b>${p.rub} ₽</b><br>
          • СБП: <code>${esc(pay.sbp_phone)}</code> (${esc(pay.sbp_bank)}, ${esc(pay.sbp_recipient)})
          <button class="btn btn-sm" style="margin-left:6px;" onclick="copyText('${esc(pay.sbp_phone)}', 'Номер СБП скопирован')">📋</button>
        </div>
        <div class="sub-label">Скриншот чека или PDF</div>
        <input id="proSbpFile" class="field" type="file" accept="image/*,.pdf" style="margin-bottom:10px;" />
        <button id="proSbpBtn" class="btn btn-primary" style="width:100%;" onclick="submitProSbp()">📤 Отправить чек на проверку</button>
      </div>
      <div id="proCryptoBox" class="hidden" style="margin-top:12px;">
        <div class="grid-2">
          <button class="btn btn-cyan" onclick="if(state.proCryptoInv) openExternalLink(state.proCryptoInv.pay_url)">🪙 Оплатить</button>
          <button class="btn btn-primary" onclick="checkProCrypto()">🔄 Проверить</button>
        </div>
      </div>
    `;
  } catch {}
}

async function openAdminPanel() {
  haptic("light");
  hideAllViews();
  const box = document.getElementById("viewAdmin");
  box.classList.remove("hidden");
  box.innerHTML = `<div class="empty">Загружаю админ-панель...</div>`;

  if (tg?.BackButton) {
    tg.BackButton.show();
    tg.BackButton.offClick(goBack);
    tg.BackButton.onClick(() => switchNav("profile"));
  }

  try {
    const d = await api("/api/admin/overview");
    if (!d.ok) {
      box.innerHTML = `<div class="empty">${esc(d.error || "Нет доступа")}<br><br><button class="btn" onclick="switchNav('profile')">Назад</button></div>`;
      return;
    }
    const st = d.stats;
    const mst = d.mon_stats;
    const histHtml = (d.history || []).length
      ? d.history.map(h => `
          <div class="map-row" style="font-size:12px; align-items:flex-start;">
            <div>
              <div><b>${esc(h.name)}</b></div>
              <div style="color:var(--muted);">${esc(h.note)}</div>
            </div>
            <code style="font-size:10px; color:var(--muted); white-space:nowrap;">${esc(h.date)}</code>
          </div>
        `).join("")
      : `<div style="font-size:12px; color:var(--muted);">Событий пока нет.</div>`;

    box.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        <button class="btn" onclick="switchNav('profile')">← Профиль</button>
        <button class="btn btn-sm" onclick="openAdminPanel()">🔄 Обновить</button>
      </div>

      <div class="card is-top">
        <div class="section-title"><span>🛠 Статистика проекта</span></div>
        <div style="font-size:13px; line-height:1.7;">
          👤 Пользователей: <b>${st.users}</b> (PRO: <b>${st.pro_users}</b>)<br>
          🖥 Серверов: <b>${st.servers}</b> (в каталоге: <b>${mst.public_cnt}</b>)<br>
          🥇 ТОП: <b>${mst.top_cnt}/${d.limits.top_max}</b> · 🚀 Буст: <b>${mst.boost_cnt}/${d.limits.boost_max}</b> · 💎 VIP: <b>${mst.vip_cnt}</b><br>
          🔔 Радаров: <b>${st.radars}</b> · 🎁 Розыгрышей: <b>${st.giveaways}</b> · 💎 Продаж VIP: <b>${st.vip_sales}</b>
        </div>
        <button id="admBackupBtn" class="btn btn-cyan" style="width:100%; margin-top:12px;" onclick="adminSendBackup()">💾 Выслать бэкап (.db) в чат</button>
      </div>

      <div class="card">
        <div class="section-title"><span>⚡ Выдать PRO пользователю</span></div>
        <div class="grid-2" style="margin-bottom:10px;">
          <input id="admProUid" class="field" type="number" placeholder="Telegram ID" />
          <input id="admProDays" class="field" type="number" value="30" placeholder="Дней" />
        </div>
        <button id="admProBtn" class="btn btn-primary" style="width:100%;" onclick="adminGrantPro()">Выдать PRO</button>
      </div>

      <div class="card">
        <div class="section-title"><span>📢 Массовая рассылка (HTML)</span></div>
        <textarea id="admBcText" class="field textarea" rows="3" placeholder="Текст рассылки всем пользователям..."></textarea>
        <button id="admBcBtn" class="btn btn-danger" style="width:100%; margin-top:10px;" onclick="adminBroadcast()">Отправить всем</button>
      </div>

      <div class="card">
        <div class="section-title"><span>📜 Журнал каталога (ТОП / Буст)</span></div>
        ${histHtml}
      </div>
    `;
  } catch {
    box.innerHTML = `<div class="empty">Ошибка загрузки.<br><br><button class="btn" onclick="switchNav('profile')">Назад</button></div>`;
  }
}

async function adminSendBackup() {
  const btn = document.getElementById("admBackupBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api("/api/admin/backup", { method: "POST" });
    showToast(res.message || res.error || "Готово");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function adminGrantPro() {
  const user_id = (document.getElementById("admProUid")?.value || "").trim();
  const days = (document.getElementById("admProDays")?.value || "").trim();
  if (!user_id || !days) { showToast("Укажите ID и дни"); return; }
  const btn = document.getElementById("admProBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api("/api/admin/grant-pro", { method: "POST", body: JSON.stringify({ user_id, days }) });
    showToast(res.message || res.error || "Готово");
    if (res.ok) document.getElementById("admProUid").value = "";
  } finally {
    if (btn) btn.disabled = false;
  }
}

function adminBroadcast() {
  const text = (document.getElementById("admBcText")?.value || "").trim();
  if (text.length < 2) { showToast("Введите текст рассылки"); return; }
  askConfirm("Отправить эту рассылку ВСЕМ пользователям бота?", async () => {
    const btn = document.getElementById("admBcBtn");
    if (btn) btn.disabled = true;
    haptic("heavy");
    try {
      const res = await api("/api/admin/broadcast", { method: "POST", body: JSON.stringify({ text }) });
      showToast(res.message || res.error || "Готово");
      if (res.ok) document.getElementById("admBcText").value = "";
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}

async function adminGiftServer(sid) {
  const pack_code = document.getElementById("admGiftSelect")?.value || "";
  if (!pack_code) return;
  haptic("medium");
  const res = await api(`/api/admin/server/${sid}/gift`, { method: "POST", body: JSON.stringify({ pack_code }) });
  showToast(res.message || res.error || "Готово");
  if (res.ok) openServer(sid);
}

function adminBanServer(sid, isBanned) {
  const msg = isBanned ? "Разблокировать сервер в каталоге?" : "Скрыть и заблокировать сервер в каталоге?";
  askConfirm(msg, async () => {
    haptic("medium");
    const res = await api(`/api/admin/server/${sid}/ban`, { method: "POST" });
    showToast(res.message || res.error || "Готово");
    if (res.ok) openServer(sid);
  });
}

async function toggleProfileSetting(field) {
  haptic("light");
  const res = await api("/api/profile/toggle", { method: "POST", body: JSON.stringify({ field }) });
  showToast(res.message || res.error || "Готово");
}

function toggleProSbp() {
  haptic("light");
  document.getElementById("proSbpBox")?.classList.toggle("hidden");
}

async function payProStars() {
  haptic("medium");
  const res = await api("/api/pro/pay", { method: "POST", body: JSON.stringify({ method: "stars" }) });
  if (!res.ok) { showToast(res.error || "Ошибка создания счёта"); return; }
  openTgInvoice(res.invoice_url, () => { state.toolsLoaded = false; loadProfile(); });
}

async function submitProSbp() {
  const inp = document.getElementById("proSbpFile");
  const file = inp?.files?.[0] || null;
  if (!file) { showToast("Прикрепите скриншот чека"); return; }
  const btn = document.getElementById("proSbpBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const fd = new FormData();
    fd.append("file", file);
    const res = await api("/api/pro/pay", { method: "POST", body: fd });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      if (inp) inp.value = "";
      document.getElementById("proSbpBox")?.classList.add("hidden");
    }
  } catch {
    showToast("Ошибка отправки чека");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function payProCrypto() {
  haptic("medium");
  const res = await api("/api/pro/pay", { method: "POST", body: JSON.stringify({ method: "crypto" }) });
  if (!res.ok) { showToast(res.error || "Ошибка CryptoBot"); return; }
  state.proCryptoInv = res;
  document.getElementById("proCryptoBox")?.classList.remove("hidden");
  openExternalLink(res.pay_url);
}

async function checkProCrypto() {
  if (!state.proCryptoInv) return;
  haptic("medium");
  const res = await api("/api/pro/crypto-check", { method: "POST", body: JSON.stringify({ invoice_id: state.proCryptoInv.invoice_id }) });
  showToast(res.message || res.error || "Готово");
  if (res.paid) {
    state.proCryptoInv = null;
    state.toolsLoaded = false;
    loadProfile();
  }
}

// ==============================================================================
// 6. ПРОДВИЖЕНИЕ СЕРВЕРА (ТОП / БУСТ / VIP) И МАГАЗИН VIP
// ==============================================================================

async function openPromoModal(sid) {
  haptic("light");
  modalServerId = sid;
  state.promoSelectedPack = null;
  state.promoCrypto = null;
  document.getElementById("promoPayStep")?.classList.add("hidden");
  document.getElementById("promoSbpBox")?.classList.add("hidden");
  document.getElementById("promoCryptoBox")?.classList.add("hidden");
  document.getElementById("promoStatusBox").innerHTML = `<div style="font-size:12px; color:var(--muted);">Загружаю тарифы...</div>`;
  document.getElementById("promoPackList").innerHTML = "";
  document.getElementById("promoModal").classList.add("open");

  try {
    const d = await api(`/api/server/${sid}/promo`);
    if (!d.ok) { showToast(d.error || "Ошибка загрузки"); closeModal("promoModal"); return; }
    state.promoData = d;
    const st = d.status;
    const tags = [];
    if (st.is_top) tags.push(`🥇 ТОП #${st.top_slot} (до ${st.top_until})`);
    if (st.is_boost) tags.push(`🚀 Буст #${st.boost_pos} (кр.: ${st.boost_rounds})`);
    if (st.is_vip) tags.push(`💎 VIP (до ${st.vip_until})`);

    const topWaitHtml = (d.top_free_count === 0 && !st.is_top)
      ? `<div style="margin-top:8px; font-size:11px; color:var(--gold);">
           Все слоты ТОП (${d.top_max}/${d.top_max}) заняты${d.top_earliest_until ? ` до ${esc(d.top_earliest_until)}` : ""}.
           <button class="btn btn-sm btn-cyan" style="margin-top:6px; width:100%;" onclick="subscribeTopWaitlist()">🔔 Уведомить о свободном ТОПе</button>
         </div>`
      : `<div style="font-size:11px; color:var(--muted); margin-top:4px;">Свободных слотов ТОП: <b style="color:var(--green)">${d.top_free_count}/${d.top_max}</b></div>`;

    document.getElementById("promoStatusBox").innerHTML = `
      <div style="font-size:12px; color:#cbd5e1;">${tags.length ? tags.join(" · ") : "Активного продвижения пока нет"}</div>
      ${topWaitHtml}
    `;

    const ico = { boost: "🚀", top: "🥇", vip: "💎" };
    document.getElementById("promoPackList").innerHTML = `<div style="display:flex; flex-direction:column; gap:7px;">` +
      (d.packages || []).map(p => `
        <button class="btn btn-topic" data-pack="${esc(p.code)}" style="justify-content:space-between; width:100%;" onclick="selectPromoPack('${esc(p.code)}')">
          <span>${ico[p.type] || "✨"} ${esc(p.title)}</span>
          <span style="color:var(--muted); font-size:11px;">${p.rub} ₽ / ${p.stars} ⭐</span>
        </button>
      `).join("") + `</div>`;
  } catch {
    showToast("Ошибка сети");
    closeModal("promoModal");
  }
}

function selectPromoPack(code) {
  haptic("light");
  const d = state.promoData;
  if (!d) return;
  const pack = (d.packages || []).find(p => p.code === code);
  if (!pack) return;
  state.promoSelectedPack = pack;
  state.promoCrypto = null;

  document.querySelectorAll("#promoPackList .btn-topic").forEach(b => {
    b.classList.toggle("active", b.dataset.pack === code);
  });

  const pay = d.payments || {};
  document.getElementById("promoSelectedTitle").textContent = `Оплата: ${pack.title}`;
  document.getElementById("promoPayButtons").innerHTML = `
    <button class="btn btn-primary" onclick="payPromoStars()">⭐ Telegram Stars — ${pack.stars} ⭐</button>
    ${pay.sbp_enabled ? `<button class="btn btn-cyan" onclick="showPromoSbp()">💳 СБП — ${pack.rub} ₽</button>` : ""}
    ${pay.crypto_enabled ? `<button class="btn" onclick="payPromoCrypto()">🪙 CryptoBot — ${pack.usd} USDT</button>` : ""}
  `;
  document.getElementById("promoSbpBox")?.classList.add("hidden");
  document.getElementById("promoCryptoBox")?.classList.add("hidden");
  document.getElementById("promoPayStep")?.classList.remove("hidden");
}

async function subscribeTopWaitlist() {
  haptic("medium");
  const res = await api("/api/top-waitlist", { method: "POST" });
  showToast(res.message || res.error || "Готово");
}

async function payPromoStars() {
  if (!state.promoSelectedPack) return;
  haptic("medium");
  const res = await api(`/api/server/${modalServerId}/promo/pay`, {
    method: "POST",
    body: JSON.stringify({ pack_code: state.promoSelectedPack.code, method: "stars" })
  });
  if (!res.ok) { showToast(res.error || "Ошибка"); return; }
  openTgInvoice(res.invoice_url, () => { closeModal("promoModal"); openServer(modalServerId); });
}

function showPromoSbp() {
  const pack = state.promoSelectedPack;
  const pay = state.promoData?.payments;
  if (!pack || !pay) return;
  haptic("light");
  document.getElementById("promoSbpInfo").innerHTML = `
    • Пакет: <b>${esc(pack.title)}</b><br>
    • Сумма: <b>${pack.rub} ₽</b><br>
    • СБП: <code>${esc(pay.sbp_phone)}</code> (${esc(pay.sbp_bank)}, ${esc(pay.sbp_recipient)})
    <button class="btn btn-sm" style="margin-left:6px;" onclick="copyText('${esc(pay.sbp_phone)}', 'Номер СБП скопирован')">📋</button>
  `;
  document.getElementById("promoSbpFile").value = "";
  document.getElementById("promoCryptoBox")?.classList.add("hidden");
  document.getElementById("promoSbpBox")?.classList.remove("hidden");
}

async function submitPromoSbp() {
  const pack = state.promoSelectedPack;
  const inp = document.getElementById("promoSbpFile");
  const file = inp?.files?.[0] || null;
  if (!pack || !file) { showToast("Прикрепите скриншот чека"); return; }
  const btn = document.getElementById("promoSbpBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const fd = new FormData();
    fd.append("pack_code", pack.code);
    fd.append("file", file);
    const res = await api(`/api/server/${modalServerId}/promo/pay`, { method: "POST", body: fd });
    showToast(res.message || res.error || "Готово");
    if (res.ok) closeModal("promoModal");
  } catch {
    showToast("Ошибка отправки чека");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function payPromoCrypto() {
  const pack = state.promoSelectedPack;
  if (!pack) return;
  haptic("medium");
  const res = await api(`/api/server/${modalServerId}/promo/pay`, {
    method: "POST",
    body: JSON.stringify({ pack_code: pack.code, method: "crypto" })
  });
  if (!res.ok) { showToast(res.error || "Ошибка CryptoBot"); return; }
  state.promoCrypto = res;
  document.getElementById("promoSbpBox")?.classList.add("hidden");
  document.getElementById("promoCryptoBox")?.classList.remove("hidden");
  openExternalLink(res.pay_url);
}

function openPromoCryptoLink() {
  if (state.promoCrypto?.pay_url) openExternalLink(state.promoCrypto.pay_url);
}

async function checkPromoCrypto() {
  if (!state.promoCrypto) return;
  haptic("medium");
  const res = await api("/api/promo/crypto-check", {
    method: "POST",
    body: JSON.stringify({ order_id: state.promoCrypto.order_id, invoice_id: state.promoCrypto.invoice_id })
  });
  showToast(res.message || res.error || "Готово");
  if (res.paid) { closeModal("promoModal"); openServer(modalServerId); }
}

function openVipBuyModal(pid) {
  const prods = state.currentDetail?.vip_products || [];
  const p = prods.find(x => x.id === pid);
  if (!p) return;
  haptic("light");
  state.vipBuyProduct = p;
  document.getElementById("vipBuyTitle").textContent = `${p.title} (${p.days} дн.) — ${p.price_stars} ⭐`;
  document.getElementById("vipBuyAuth").value = "";
  document.getElementById("vipBuyPass").value = "";
  document.getElementById("vipBuyPassWrap").classList.remove("hidden");
  document.getElementById("vipBuyModal").classList.add("open");
}

function onVipAuthInput() {
  const val = (document.getElementById("vipBuyAuth")?.value || "").trim().toUpperCase();
  document.getElementById("vipBuyPassWrap")?.classList.toggle("hidden", val.startsWith("STEAM_"));
}

async function submitVipBuy() {
  const p = state.vipBuyProduct;
  if (!p) return;
  const player_auth = (document.getElementById("vipBuyAuth")?.value || "").trim();
  const player_pass = (document.getElementById("vipBuyPass")?.value || "").trim();
  if (!player_auth) { showToast("Введите SteamID или Ник"); return; }
  if (!player_auth.toUpperCase().startsWith("STEAM_") && !player_pass) { showToast("Придумайте пароль для входа по нику"); return; }
  const btn = document.getElementById("vipBuySubmitBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api("/api/vip/buy", {
      method: "POST",
      body: JSON.stringify({ product_id: p.id, player_auth, player_pass })
    });
    if (!res.ok) { showToast(res.error || "Ошибка"); return; }
    openTgInvoice(res.invoice_url, () => closeModal("vipBuyModal"));
  } catch {
    showToast("Ошибка соединения");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderVipProductsManage(prods, sid) {
  if (!prods || !prods.length) return `<div style="font-size:12px; color:var(--muted);">Тарифов пока нет.</div>`;
  return prods.map(p => `
    <div class="radar-item">
      <div style="min-width:0; flex:1;">
        <div style="font-size:13px; font-weight:700;">💎 ${esc(p.title)} — <span style="color:var(--gold)">${p.price_stars} ⭐</span></div>
        <div style="font-size:11px; color:var(--muted);">Флаги: <code>${esc(p.flags)}</code> · ${p.days} дн. · ${esc((p.delivery_method || "ftp").toUpperCase())}</div>
      </div>
      <button class="btn btn-sm btn-danger" onclick="deleteVipProduct(${sid}, ${p.id})">🗑</button>
    </div>
  `).join("");
}

function openVipAddModal(sid) {
  haptic("light");
  modalServerId = sid;
  document.getElementById("vipAddTitle").value = "";
  document.getElementById("vipAddFlags").value = "t";
  document.getElementById("vipAddDays").value = "30";
  document.getElementById("vipAddStars").value = "100";
  document.getElementById("vipAddModal").classList.add("open");
}

async function submitVipProductAdd() {
  const title = document.getElementById("vipAddTitle").value.trim();
  const flags = document.getElementById("vipAddFlags").value.trim();
  const days = Number(document.getElementById("vipAddDays").value || 30);
  const price_stars = Number(document.getElementById("vipAddStars").value || 0);
  if (!title || !flags || days <= 0 || price_stars <= 0) { showToast("Заполните все поля тарифа"); return; }
  const btn = document.getElementById("vipAddSubmitBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api(`/api/server/${modalServerId}/vip-products`, {
      method: "POST",
      body: JSON.stringify({ title, flags, days, price_stars })
    });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      closeModal("vipAddModal");
      if (state.currentDetail) state.currentDetail.vip_products = res.vip_products || [];
      const box = document.getElementById("vipManageBox");
      if (box) box.innerHTML = renderVipProductsManage(res.vip_products || [], modalServerId);
    }
  } catch {
    showToast("Ошибка сохранения");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function deleteVipProduct(sid, pid) {
  haptic("medium");
  const res = await api(`/api/server/${sid}/vip-products/${pid}`, { method: "DELETE" });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    if (state.currentDetail) state.currentDetail.vip_products = res.vip_products || [];
    const box = document.getElementById("vipManageBox");
    if (box) box.innerHTML = renderVipProductsManage(res.vip_products || [], sid);
  }
}

// ==============================================================================
// 7. КАРТОЧКА СЕРВЕРА (ОБЗОР + ИГРОКИ С КИК/БАН + УПРАВЛЕНИЕ + ТИКЕТЫ + ПАТРУЛЬ)
// ==============================================================================

async function openServer(id, initialTab = "overview") {
  haptic("light");
  if (state.currentServerId !== id) state.prevNav = state.nav;
  state.currentServerId = id;
  state.detailTab = initialTab;
  state.playersLoadedFor = null;
  state.lastCrashPlugin = "";

  hideAllViews();
  const detail = document.getElementById("viewDetail");
  detail.classList.remove("hidden");
  detail.innerHTML = `<div class="empty">Загружаю телеметрию сервера...</div>`;

  if (tg?.BackButton) {
    tg.BackButton.show();
    tg.BackButton.offClick(goBack);
    tg.BackButton.onClick(goBack);
  }

  try {
    const d = await api(`/api/server/${id}`);
    if (!d.ok) {
      detail.innerHTML = `<div class="empty">${esc(d.error || "Сервер недоступен")}<br><br><button class="btn" onclick="goBack()">Назад</button></div>`;
      return;
    }
    state.currentDetail = d;
    state.currentRadars = d.radars || [];
    renderServerDetail(d);
    if (initialTab !== "overview") switchDetailTab(initialTab);
  } catch {
    detail.innerHTML = `<div class="empty">Ошибка сети.<br><br><button class="btn" onclick="goBack()">Назад</button></div>`;
  }
}

function goBack() {
  if (state.chart) { state.chart.destroy(); state.chart = null; }
  switchNav(state.prevNav || "catalog");
}

function switchDetailTab(tabName) {
  haptic("light");
  state.detailTab = tabName;
  document.getElementById("subtabOverview")?.classList.toggle("active", tabName === "overview");
  document.getElementById("subtabPlayers")?.classList.toggle("active", tabName === "players");
  document.getElementById("subtabManage")?.classList.toggle("active", tabName === "manage");
  document.getElementById("panelOverview")?.classList.toggle("hidden", tabName !== "overview");
  document.getElementById("panelPlayers")?.classList.toggle("hidden", tabName !== "players");
  document.getElementById("panelManage")?.classList.toggle("hidden", tabName !== "manage");

  if (tabName === "players" && state.playersLoadedFor !== state.currentServerId) {
    loadServerPlayers(state.currentServerId);
  }
}

async function loadServerPlayers(sid) {
  const box = document.getElementById("playersListBox");
  if (!box) return;
  box.innerHTML = `<div class="empty" style="padding:20px 8px;">Опрашиваю сервер по A2S...</div>`;
  try {
    const res = await api(`/api/server/${sid}/players`);
    if (!res.ok) { box.innerHTML = `<div class="empty" style="padding:20px 8px;">${esc(res.error || "Ошибка запроса")}</div>`; return; }
    state.playersLoadedFor = sid;
    const cntEl = document.getElementById("playersTabCount");
    if (cntEl) cntEl.textContent = res.online ? res.human_players : 0;
    if (!res.online) { box.innerHTML = `<div class="empty" style="padding:20px 8px;">Сервер сейчас не отвечает.</div>`; return; }

    const pl = res.players || [];
    const canMod = Boolean(state.currentDetail && (state.currentDetail.role === "owner" || state.currentDetail.role === "helper") && state.currentDetail.has_rcon);
    const metaLine = `<div style="font-size:11px; color:var(--muted); margin-bottom:8px;">
      Живых: <b style="color:var(--text)">${res.human_players}/${res.max_players}</b>${res.bots ? ` · Ботов: ${res.bots}` : ""} · Карта: <code>${esc(res.map || "—")}</code>
    </div>`;

    if (!pl.length) {
      box.innerHTML = metaLine + `<div class="empty" style="padding:18px 8px;">Сейчас на сервере нет игроков или список скрыт настройками сервера.</div>`;
      return;
    }

    const header = `
      <div class="player-row player-head">
        <span>#</span><span>Игрок</span><span style="text-align:center;">Фраги</span><span style="text-align:right;">${canMod ? "Действ." : "Время"}</span>
      </div>`;
    const rows = pl.map((p, idx) => {
      const rCls = idx === 0 ? "top1" : (idx === 1 ? "top2" : (idx === 2 ? "top3" : ""));
      const safeAttr = esc(p.name).replace(/'/g, "\\'");
      const rightCol = canMod
        ? `<div style="text-align:right;"><button class="btn btn-sm btn-danger" style="padding:3px 8px;" onclick="openPlayerActionModal('${safeAttr}')">⚡</button></div>`
        : `<span class="p-time">${formatDuration(p.duration)}</span>`;
      return `
        <div class="player-row">
          <span class="p-rank ${rCls}">${idx + 1}</span>
          <span class="p-name">${esc(p.name)}</span>
          <span class="p-score">${Number(p.score || 0)}</span>
          ${rightCol}
        </div>
      `;
    }).join("");

    box.innerHTML = metaLine + header + rows;
  } catch {
    box.innerHTML = `<div class="empty" style="padding:20px 8px;">Не удалось получить список игроков.</div>`;
  }
}

function openPlayerActionModal(playerName) {
  haptic("light");
  state.actionPlayerName = playerName;
  document.getElementById("playerActionName").textContent = `👤 ${playerName}`;
  document.getElementById("playerActionModal").classList.add("open");
}

function execPlayerAction(action) {
  const target = state.actionPlayerName;
  if (!target || !state.currentServerId) return;
  const lbl = { kick: "кикнуть", ban1d: "забанить на 24ч", banperm: "забанить навсегда" }[action] || action;
  askConfirm(`Точно ${lbl} игрока «${target}»?`, async () => {
    closeModal("playerActionModal");
    await runRcon(state.currentServerId, { action, target });
    setTimeout(() => loadServerPlayers(state.currentServerId), 900);
  });
}

function renderOpenTickets(tickets, sid) {
  if (!tickets || !tickets.length) {
    return `<div style="font-size:12px; color:var(--muted);">Открытых обращений нет.</div>`;
  }
  return tickets.map(t => {
    const tag = t.username ? ` (@${t.username})` : "";
    return `
      <div class="radar-item" style="flex-direction:column; align-items:stretch;">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
          <span style="font-size:12px; font-weight:800; color:var(--gold);">#${t.id} · ${esc(t.topic)}</span>
          <code style="font-size:10px; color:var(--muted);">${esc(t.created_at)}</code>
        </div>
        <div style="font-size:11px; color:var(--muted);">От: <b>${esc(t.full_name)}</b>${esc(tag)}</div>
        <div style="font-size:12px; color:#cbd5e1; margin:4px 0 8px; line-height:1.4;">${esc(t.text)}</div>
        <div class="grid-2">
          <button class="btn btn-sm btn-cyan" onclick="openTicketReplyModal(${t.id})">💬 Ответить</button>
          <button class="btn btn-sm" onclick="closeServerTicket(${sid}, ${t.id})">✅ Закрыть</button>
        </div>
      </div>
    `;
  }).join("");
}

function openTicketReplyModal(tid) {
  haptic("light");
  state.replyTicketId = tid;
  document.getElementById("ticketReplyTitle").textContent = `💬 Ответ по заявке #${tid}`;
  document.getElementById("ticketReplyInput").value = "";
  document.getElementById("ticketReplyModal").classList.add("open");
}

async function submitTicketReply() {
  const tid = state.replyTicketId;
  const sid = state.currentServerId;
  const text = (document.getElementById("ticketReplyInput")?.value || "").trim();
  if (!tid || !sid || text.length < 2) { showToast("Введите текст ответа"); return; }
  const btn = document.getElementById("ticketReplyBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api(`/api/server/${sid}/tickets/${tid}/reply`, { method: "POST", body: JSON.stringify({ text }) });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      closeModal("ticketReplyModal");
      const box = document.getElementById("ticketsManageBox");
      if (box) box.innerHTML = renderOpenTickets(res.open_tickets || [], sid);
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function closeServerTicket(sid, tid) {
  haptic("light");
  const res = await api(`/api/server/${sid}/tickets/${tid}/close`, { method: "POST" });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    const box = document.getElementById("ticketsManageBox");
    if (box) box.innerHTML = renderOpenTickets(res.open_tickets || [], sid);
  }
}

async function sendPatrolSma(sid) {
  haptic("medium");
  const res = await api(`/api/server/${sid}/patrol-sma`, { method: "POST" });
  showToast(res.message || res.error || "Готово");
}

function detachWidget(sid) {
  askConfirm("Отвязать живой виджет от группы/канала?", async () => {
    haptic("medium");
    const res = await api(`/api/server/${sid}/widget`, { method: "DELETE" });
    showToast(res.message || res.error || "Готово");
    if (res.ok) openServer(sid, "manage");
  });
}

function renderHelpersList(helpers, sid) {
  if (!helpers || !helpers.length) return `<div style="font-size:12px; color:var(--muted); margin-bottom:10px;">Помощников пока нет.</div>`;
  return `<div style="margin-bottom:10px;">` + helpers.map(h => {
    const nm = h.full_name || `ID ${h.helper_id}`;
    const un = h.username ? ` (@${h.username})` : "";
    return `
      <div class="radar-item">
        <div style="min-width:0;">
          <div style="font-size:13px; font-weight:700;">${esc(nm)}${esc(un)}</div>
          <div style="font-size:11px; color:var(--muted);">ID: <code>${h.helper_id}</code></div>
        </div>
        <button class="btn btn-sm btn-danger" onclick="removeHelper(${sid}, ${h.helper_id})">🗑</button>
      </div>
    `;
  }).join("") + `</div>`;
}

function renderBoostsList(boosts) {
  if (!boosts || !boosts.length) return `<div style="font-size:12px; color:var(--muted); margin-bottom:10px;">Записей о раскрутках пока нет.</div>`;
  return `<div style="margin-bottom:10px;">` + boosts.map(b => {
    const roiText = b.cost_per_player !== null ? ` · ${b.cost_per_player} ₽/игр.` : "";
    const statusBadge = b.is_active ? `<span class="badge b-ok">Активен</span>` : `<span class="badge b-std">Завершён</span>`;
    return `
      <div class="radar-item">
        <div style="min-width:0; flex:1;">
          <div style="font-size:13px; font-weight:700; display:flex; align-items:center; gap:6px;">
            <span>${esc(b.service_name)}</span>${statusBadge}
          </div>
          <div style="font-size:11px; color:var(--muted); margin-top:2px;">
            ${b.cost_rub} ₽ · До ${b.players_before} → Пик <b style="color:var(--text)">${b.peak_players}</b>${roiText}
          </div>
        </div>
        <span class="delta-pos">+${b.gain}</span>
      </div>
    `;
  }).join("") + `</div>`;
}

function renderGiveawayBox(gw, sid) {
  if (gw) {
    return `
      <div style="font-size:13px; line-height:1.5; margin-bottom:10px;">
        <div>Приз: <b style="color:var(--gold)">${esc(gw.prize_title)}</b></div>
        <div style="color:var(--muted); font-size:12px;">Итоги: ${esc(gw.ends_at)} · Голосов: <b>${gw.votes_cnt}</b> (участников: <b>${gw.people_cnt}</b>)</div>
      </div>
      <button class="btn btn-danger" style="width:100%;" onclick="cancelGiveaway(${sid}, ${gw.id})">❌ Завершить досрочно</button>
    `;
  }
  return `
    <p class="modal-hint" style="margin-bottom:10px;">Игроки голосуют каждый день ради приза — бот сам выберет победителя по завершении.</p>
    <button class="btn btn-primary" style="width:100%;" onclick="openGiveawayModal(${sid})">🎉 Запустить розыгрыш VIP</button>
  `;
}

function buildManagePanelHtml(d) {
  const s = d.server;
  const isOwner = d.role === "owner";
  const modOpts = (d.mods || []).map(m =>
    `<option value="${esc(m)}" ${m === s.mod_type ? "selected" : ""}>${esc(m)}</option>`
  ).join("");

  const p = d.patrol || {};
  const patrolWidgetBlock = isOwner ? `
    <div class="card">
      <div class="section-title">
        <span>🛡 Патруль /report и 📌 Виджет</span>
      </div>
      <div style="font-size:12px; color:var(--muted); margin-bottom:8px; line-height:1.5;">
        • Чат админов: ${p.admin_chat_id ? `<b style="color:var(--green)">привязан</b> (<code>${p.admin_chat_id}</code>)` : `напишите в группе <code>/bind_chat ${s.id}</code>`}<br>
        • Живой виджет: ${p.widget_chat_id ? `<b style="color:var(--green)">активен</b> (<code>${p.widget_chat_id}</code>)` : `в группе <code>/widget ${s.id}</code> · в канале <code>/widget ${s.id} ${esc(p.widget_code || "")}</code>`}
      </div>
      <div class="sub-label">Конфиг для amxx.cfg</div>
      <pre class="console-out" style="margin-top:0; margin-bottom:8px;">${esc(p.amxx_cfg || "")}</pre>
      <div class="grid-2" style="margin-bottom:${p.widget_chat_id ? "8px" : "0"};">
        <button class="btn btn-cyan" onclick="copyText(state.currentDetail?.patrol?.amxx_cfg || '', 'Конфиг amxx.cfg скопирован!')">📋 Копировать cfg</button>
        <button class="btn btn-primary" onclick="sendPatrolSma(${s.id})">📥 .sma в чат</button>
      </div>
      ${p.widget_chat_id ? `<button class="btn btn-danger" style="width:100%;" onclick="detachWidget(${s.id})">🗑 Отвязать живой виджет</button>` : ""}
    </div>
  ` : "";

  const ownerBlocks = isOwner ? `
    <div class="card">
      <div class="section-title">
        <span>💎 Магазин автодоната VIP</span>
        <button class="btn btn-primary btn-sm" onclick="openVipAddModal(${s.id})">➕ Тариф</button>
      </div>
      <div id="vipManageBox">${renderVipProductsManage(d.vip_products, s.id)}</div>
    </div>

    <div class="card">
      <div class="section-title"><span>🎁 Розыгрыш VIP за голоса</span></div>
      <div id="gwManageBox">${renderGiveawayBox(d.giveaway, s.id)}</div>
    </div>

    <div class="card">
      <div class="section-title">
        <span>📊 Трекер раскруток (ROI)</span>
        <button class="btn btn-primary btn-sm" onclick="openBoostModal(${s.id})">➕ Записать</button>
      </div>
      <div id="boostsListBox">${renderBoostsList(d.boosts)}</div>
    </div>

    <div class="card">
      <div class="section-title">
        <span>🩺 Логи крашей по FTP (ИИ)</span>
        <span style="color:${d.has_ftp ? "var(--green)" : "var(--muted)"};">${d.has_ftp ? "FTP ✅" : "Нет FTP"}</span>
      </div>
      <p class="modal-hint" style="margin-bottom:10px;">Бот скачает свежий <code>error_*.log</code>, разберёт ошибку с ИИ и предложит отключить проблемный плагин.</p>
      <button id="ftpLogBtn" class="btn btn-cyan" style="width:100%;" onclick="checkFtpLog(${s.id})">🔎 Проверить логи по FTP</button>
      <div id="ftpLogResult" class="hidden" style="margin-top:10px;"></div>
    </div>

    ${patrolWidgetBlock}

    <div class="card">
      <div class="section-title"><span>📝 Карточка в каталоге</span></div>
      <div class="toggle-row">
        <span>Показывать в общем каталоге</span>
        <label class="switch">
          <input id="setPublic" type="checkbox" ${s.is_public ? "checked" : ""} />
          <span class="slider"></span>
        </label>
      </div>
      <div class="sub-label" style="margin-top:10px;">Мод сервера</div>
      <select id="setMod" class="field" style="margin-bottom:10px;">${modOpts}</select>
      <div class="sub-label">Описание (до 250 символов)</div>
      <textarea id="setDesc" class="field textarea" rows="3" maxlength="250" placeholder="Правила, бонусы, контакты...">${esc(s.description || "")}</textarea>
      <button class="btn btn-primary" style="width:100%; margin-top:10px;" onclick="saveCatalogSettings(${s.id})">Сохранить карточку</button>
    </div>

    <div class="card">
      <div class="section-title"><span>🤖 Автопилот и сводка</span></div>
      <div class="toggle-row">
        <span>Автосмена карты при пустом сервере</span>
        <label class="switch">
          <input id="setApEnabled" type="checkbox" ${d.autopilot_enabled ? "checked" : ""} />
          <span class="slider"></span>
        </label>
      </div>
      <div class="toggle-row">
        <span>☀️ Утренняя сводка (09:00 МСК)</span>
        <label class="switch">
          <input id="setDigest" type="checkbox" ${d.daily_digest ? "checked" : ""} />
          <span class="slider"></span>
        </label>
      </div>
      <div class="grid-2" style="margin-top:10px; margin-bottom:10px;">
        <div>
          <div class="sub-label">Порог игроков (<)</div>
          <input id="setApMin" class="field" type="number" min="1" max="32" value="${d.autopilot_min_players || 5}" />
        </div>
        <div>
          <div class="sub-label">Целевая карта</div>
          <input id="setApMap" class="field" type="text" value="${esc(d.autopilot_map || "de_dust2")}" />
        </div>
      </div>
      <button class="btn btn-primary" style="width:100%;" onclick="saveAutopilotSettings(${s.id})">Сохранить автопилот</button>
    </div>

    <div class="card">
      <div class="section-title">
        <span>🔧 Техработы</span>
        <span id="maintStatusText" style="color:${d.maint_until ? "var(--gold)" : "var(--muted)"};">${d.maint_until ? `До ${esc(d.maint_until)}` : "Выключены"}</span>
      </div>
      <p class="modal-hint" style="margin-bottom:10px;">Ставит тревоги о падении, обвале и автопилот на паузу.</p>
      <div class="grid-4">
        <button class="btn btn-tac" onclick="setMaintenance(${s.id}, 1)">1 ч</button>
        <button class="btn btn-tac" onclick="setMaintenance(${s.id}, 3)">3 ч</button>
        <button class="btn btn-tac" onclick="setMaintenance(${s.id}, 6)">6 ч</button>
        <button class="btn btn-cyan" onclick="setMaintenance(${s.id}, 0)">Снять</button>
      </div>
    </div>

    <div class="card">
      <div class="section-title"><span>🤝 Помощники (без паролей)</span></div>
      <div id="helpersListBox">${renderHelpersList(d.helpers, s.id)}</div>
      <div class="input-row">
        <input id="newHelperId" class="field" type="number" placeholder="Telegram ID помощника" />
        <button class="btn btn-cyan" onclick="addHelper(${s.id})">Добавить</button>
      </div>
    </div>

    <div class="card">
      <div class="section-title"><span>🔐 Пароли и опасная зона</span></div>
      <div style="display:flex; gap:6px; flex-wrap:wrap; margin-bottom:12px;">
        <span class="badge ${d.has_rcon ? "b-ok" : "b-std"}">RCON ${d.has_rcon ? "✅" : "➖"}</span>
        <span class="badge ${d.has_ftp ? "b-ok" : "b-std"}">FTP ${d.has_ftp ? "✅" : "➖"}</span>
        <span class="badge ${d.has_mysql ? "b-ok" : "b-std"}">MySQL ${d.has_mysql ? "✅" : "➖"}</span>
      </div>
      <button class="btn btn-cyan" style="width:100%; margin-bottom:9px;" onclick="openSecretsModal(${s.id})">🔑 Задать RCON / FTP / MySQL</button>
      <div class="grid-2">
        <button class="btn btn-danger" onclick="wipeSecrets(${s.id})">🧹 Стереть пароли</button>
        <button class="btn btn-danger" onclick="deleteServer(${s.id})">🗑 Удалить сервер</button>
      </div>
    </div>
  ` : "";

  return `
    <div class="card">
      <div class="section-title">
        <span>✉️ Входящие заявки игроков</span>
        <span class="badge b-vip">${(d.open_tickets || []).length}</span>
      </div>
      <div id="ticketsManageBox">${renderOpenTickets(d.open_tickets, s.id)}</div>
    </div>

    <div class="card">
      <div class="section-title">
        <span>⚡ RCON-пульт и консоль</span>
        <span style="color:${d.has_rcon ? "var(--green)" : "var(--red)"};">${d.has_rcon ? "Подключено" : "Нет пароля"}</span>
      </div>
      <div class="grid-2" style="margin-bottom:10px;">
        <button class="btn btn-tac" onclick="openMapModal(${s.id})">🗺 Сменить карту</button>
        <button class="btn btn-tac" onclick="runRcon(${s.id}, {action:'restart'})">🔄 Рестарт</button>
        <button class="btn btn-tac" onclick="runRcon(${s.id}, {action:'status'})">📋 Статус</button>
        <button class="btn btn-tac" onclick="runRcon(${s.id}, {action:'plugins'})">🧩 Плагины</button>
      </div>
      <div class="sub-label">Сообщение в игровой чат (amx_say)</div>
      <div class="input-row" style="margin-bottom:${isOwner ? "10px" : "0"};">
        <input id="rconSayInput" class="field" type="text" maxlength="160" placeholder="Текст для игроков..." />
        <button class="btn btn-cyan" onclick="sendRconSay(${s.id})">В чат</button>
      </div>
      ${isOwner ? `
        <div class="sub-label">Произвольная RCON-команда</div>
        <div class="input-row">
          <input id="rconCustomInput" class="field" type="text" maxlength="200" placeholder="Например: mp_timelimit 25" />
          <button class="btn btn-primary" onclick="sendRconCustom(${s.id})">Выполнить</button>
        </div>
      ` : ""}
      <pre id="rconOutput" class="console-out hidden"></pre>
    </div>
    ${ownerBlocks}
  `;
}

function renderServerDetail(d) {
  const s = d.server;
  const canManage = d.role === "owner" || d.role === "helper";
  const on = Boolean(s.is_online);
  const slug = cleanMapSlug(s.last_map);
  state.quickMaps = d.quick_maps || [];

  const heroImg = slug
    ? `<img class="hero-map-img" src="/static/maps/${encodeURIComponent(slug)}.jpg" data-step="0" onerror="mapImgFallback(this, '${slug}')" alt="" />`
    : "";

  const gwBanner = d.giveaway
    ? `<div class="gw-banner">
         <div style="font-weight:800; color:var(--gold);">🎁 Розыгрыш среди голосующих (до ${esc(d.giveaway.ends_at)})</div>
         <div>Приз: <b>${esc(d.giveaway.prize_title)}</b> · Голосуйте каждый день!</div>
       </div>`
    : "";

  const vipShopCard = (d.vip_products && d.vip_products.length)
    ? `<div class="card is-vip">
         <div class="section-title"><span>💎 Магазин привилегий (автовыдача)</span></div>
         <div style="display:flex; flex-direction:column; gap:7px;">
           ${d.vip_products.map(p => `
             <button class="btn btn-cyan" style="justify-content:space-between; width:100%;" onclick="openVipBuyModal(${p.id})">
               <span>💎 ${esc(p.title)} (${p.days} дн.)</span>
               <b>${p.price_stars} ⭐</b>
             </button>
           `).join("")}
         </div>
       </div>`
    : "";

  const adminModCard = d.is_admin
    ? `<div class="card is-top">
         <div class="section-title"><span>🛠 Модерация (Админ бота)</span></div>
         <div class="input-row" style="margin-bottom:8px;">
           <select id="admGiftSelect" class="field">
             ${(d.promo_packages || []).map(p => `<option value="${esc(p.code)}">${esc(p.title)}</option>`).join("")}
           </select>
           <button class="btn btn-primary" onclick="adminGiftServer(${s.id})">🎁 Выдать</button>
         </div>
         <button class="btn ${s.is_banned ? "btn-cyan" : "btn-danger"}" style="width:100%;" onclick="adminBanServer(${s.id}, ${Boolean(s.is_banned)})">
           ${s.is_banned ? "✅ Разблокировать сервер" : "🚫 Скрыть / Забанить сервер"}
         </button>
       </div>`
    : "";

  const analyticsRows = [
    ...(d.analytics.boosters || []).map(m => `<div class="map-row"><span><code>${esc(m.map)}</code></span><span class="delta-pos">+${m.avg_delta.toFixed(1)} чел.</span></div>`),
    ...(d.analytics.killers || []).map(m => `<div class="map-row"><span><code>${esc(m.map)}</code></span><span class="delta-neg">${m.avg_delta.toFixed(1)} чел.</span></div>`)
  ].join("") || `<div style="font-size:12px; color:var(--muted);">Аналитика карт появится после нескольких смен карт.</div>`;

  document.getElementById("viewDetail").innerHTML = `
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <button class="btn" onclick="goBack()">← Назад</button>
      <span class="status ${on ? "on" : "off"}"><span class="status-dot"></span>${on ? `Онлайн ${s.last_players}/${s.last_max_players}` : "Оффлайн"}</span>
    </div>

    <div class="hero-map">
      ${heroImg}
      <div class="hero-map-overlay"></div>
      <div class="hero-map-content">
        <div style="min-width:0; flex:1;">
          <div style="margin-bottom:5px;">${badgeHtml(s)}</div>
          <div style="font-size:17px; font-weight:800; margin-bottom:4px;">${esc(s.name)}</div>
          <div style="font-size:12px; color:#cbd5e1; margin-bottom:4px;">
            🗺 <code>${esc(s.last_map || "—")}</code> · ${esc(s.mod_type)}
          </div>
          <div class="ip-text">${esc(s.ip)}:${s.port}</div>
        </div>
        <div class="radar-grid"><div class="radar-blip"></div></div>
      </div>
    </div>

    ${gwBanner}

    <div class="grid-2" style="margin-bottom:8px;">
      <button class="btn btn-primary" onclick="copyConnect('${esc(s.ip)}', ${s.port})">🔗 Копировать IP</button>
      <button id="voteBtn" class="btn btn-cyan" onclick="voteServer(${s.id})">👍 Голосовать (${s.votes_total})</button>
    </div>

    <div class="grid-4" style="margin-bottom:12px;">
      <button id="favBtn" class="btn btn-sm" onclick="toggleFav(${s.id})">${d.is_favorite ? "💔 Избр." : "⭐ Избр."}</button>
      <button class="btn btn-sm" onclick="openRadarModal(${s.id})">🔔 Радар</button>
      <button class="btn btn-sm" onclick="openTicketModal(${s.id})">✉️ Админу</button>
      <button class="btn btn-sm btn-tac" style="padding:5px 4px;" onclick="openPromoModal(${s.id})">🚀 ТОП</button>
    </div>

    <div class="subtabs ${canManage ? "subtabs-3" : ""}">
      <button id="subtabOverview" class="subtab active" onclick="switchDetailTab('overview')">📊 Обзор</button>
      <button id="subtabPlayers" class="subtab" onclick="switchDetailTab('players')">👥 Игроки (<span id="playersTabCount">${s.last_players}</span>)</button>
      ${canManage ? `<button id="subtabManage" class="subtab" onclick="switchDetailTab('manage')">⚙️ Управл.</button>` : ""}
    </div>

    <div id="panelOverview">
      ${s.description ? `<div class="card" style="font-size:13px; color:#cbd5e1; line-height:1.5;">${esc(s.description)}</div>` : ""}
      ${vipShopCard}
      ${adminModCard}

      <div class="card">
        <div class="section-title">
          <span>📈 Онлайн за 24 часа</span>
          <span>Пик: <b style="color:var(--text)">${d.stats_24h.peak}</b> · Ср: <b style="color:var(--text)">${d.stats_24h.avg}</b></span>
        </div>
        <div style="height:155px;"><canvas id="onlineChart"></canvas></div>
      </div>

      <div class="card">
        <div class="section-title"><span>🎯 Аналитика карт (7 дней)</span></div>
        ${analyticsRows}
      </div>
    </div>

    <div id="panelPlayers" class="hidden">
      <div class="card">
        <div class="section-title">
          <span>👥 Сейчас на сервере</span>
          <button class="btn btn-sm" onclick="loadServerPlayers(${s.id})">🔄 Обновить</button>
        </div>
        <div id="playersListBox"></div>
      </div>
    </div>

    ${canManage ? `<div id="panelManage" class="hidden">${buildManagePanelHtml(d)}</div>` : ""}
  `;

  const ctx = document.getElementById("onlineChart").getContext("2d");
  const grad = ctx.createLinearGradient(0, 0, 0, 155);
  grad.addColorStop(0, "rgba(255, 122, 0, 0.38)");
  grad.addColorStop(1, "rgba(255, 122, 0, 0.0)");

  if (state.chart) state.chart.destroy();
  state.chart = new Chart(ctx, {
    type: "line",
    data: {
      labels: d.chart.labels,
      datasets: [{
        data: d.chart.values,
        borderColor: "#ff7a00",
        backgroundColor: grad,
        borderWidth: 2.5,
        fill: true,
        tension: 0.38,
        pointRadius: 2.5,
        pointBackgroundColor: "#00e5ff"
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { grid: { display: false }, ticks: { color: "#8b9bb4", font: { size: 10 }, maxTicksLimit: 6 } },
        y: { beginAtZero: true, grid: { color: "rgba(255,255,255,0.06)" }, ticks: { color: "#8b9bb4", font: { size: 10 }, precision: 0 } }
      }
    }
  });
}

// ==============================================================================
// 8. ДЕЙСТВИЯ ВЛАДЕЛЬЦА И ПОМОЩНИКА (RCON, НАСТРОЙКИ, РАСКРУТКИ, РОЗЫГРЫШИ, FTP)
// ==============================================================================

async function runRcon(id, payload) {
  haptic("medium");
  showToast("Выполняю RCON...");
  try {
    const res = await api(`/api/server/${id}/rcon`, { method: "POST", body: JSON.stringify(payload) });
    showToast(res.message || res.error || "Готово");
    const outEl = document.getElementById("rconOutput");
    if (outEl && res.output !== undefined) {
      outEl.textContent = res.output || "(пустой ответ от сервера)";
      outEl.classList.remove("hidden");
    }
  } catch {
    showToast("Ошибка соединения с сервером");
  }
}

async function sendRconSay(id) {
  const inp = document.getElementById("rconSayInput");
  const text = (inp?.value || "").trim();
  if (!text) { showToast("Введите текст для чата"); return; }
  await runRcon(id, { action: "say", text });
  if (inp) inp.value = "";
}

async function sendRconCustom(id) {
  const inp = document.getElementById("rconCustomInput");
  const command = (inp?.value || "").trim();
  if (!command) { showToast("Введите команду"); return; }
  await runRcon(id, { action: "custom", command });
}

let modalServerId = null;

function openBoostModal(sid) {
  haptic("light");
  modalServerId = sid;
  document.getElementById("boostServiceInput").value = "";
  document.getElementById("boostCostInput").value = "";
  document.getElementById("boostHoursInput").value = "24";
  document.getElementById("boostModal").classList.add("open");
}

async function submitBoost() {
  const service_name = document.getElementById("boostServiceInput").value.trim();
  const cost_rub = document.getElementById("boostCostInput").value.trim();
  const hours = document.getElementById("boostHoursInput").value.trim();
  if (!service_name || cost_rub === "" || !hours) { showToast("Заполните сервис, сумму и срок"); return; }
  const btn = document.getElementById("boostSubmitBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api(`/api/server/${modalServerId}/boosts`, {
      method: "POST",
      body: JSON.stringify({ service_name, cost_rub: Number(cost_rub), hours: Number(hours) })
    });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      closeModal("boostModal");
      const box = document.getElementById("boostsListBox");
      if (box) box.innerHTML = renderBoostsList(res.boosts || []);
    }
  } catch {
    showToast("Ошибка сохранения");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function openGiveawayModal(sid) {
  haptic("light");
  modalServerId = sid;
  state.gwDays = 7;
  document.getElementById("gwPrizeInput").value = "";
  document.querySelectorAll("#gwDaysGroup .btn-topic").forEach(b => {
    b.classList.toggle("active", Number(b.dataset.days) === 7);
  });
  document.getElementById("giveawayModal").classList.add("open");
}

function selectGwDays(el, days) {
  haptic("light");
  state.gwDays = days;
  document.querySelectorAll("#gwDaysGroup .btn-topic").forEach(b => b.classList.toggle("active", b === el));
}

async function submitGiveaway() {
  const prize_title = document.getElementById("gwPrizeInput").value.trim();
  if (!prize_title) { showToast("Укажите приз розыгрыша"); return; }
  const btn = document.getElementById("gwSubmitBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api(`/api/server/${modalServerId}/giveaway`, {
      method: "POST",
      body: JSON.stringify({ prize_title, days: state.gwDays })
    });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      closeModal("giveawayModal");
      openServer(modalServerId, "manage");
    }
  } catch {
    showToast("Ошибка запуска розыгрыша");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function cancelGiveaway(sid, gid) {
  askConfirm("Завершить текущий розыгрыш досрочно без выбора победителя?", async () => {
    haptic("medium");
    const res = await api(`/api/server/${sid}/giveaway/${gid}`, { method: "DELETE" });
    showToast(res.message || res.error || "Готово");
    if (res.ok) openServer(sid, "manage");
  });
}

async function checkFtpLog(sid) {
  const btn = document.getElementById("ftpLogBtn");
  const box = document.getElementById("ftpLogResult");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Читаю лог и анализирую (ИИ)..."; }
  haptic("medium");
  try {
    const res = await api(`/api/server/${sid}/ftp-log`, { method: "POST" });
    if (!res.ok) { showToast(res.error || "Ошибка чтения FTP"); return; }
    if (box) box.classList.remove("hidden");
    if (res.empty) {
      box.innerHTML = `<div style="font-size:13px; color:var(--green); padding:6px 0;">✅ ${esc(res.message || "Ошибок нет!")}</div>`;
      return;
    }
    state.lastCrashPlugin = res.plugin_name || "";
    const badge = res.used_ai ? `<span class="badge b-vip">🤖 ИИ-разбор</span>` : `<span class="badge b-std">📘 База AMXX</span>`;
    const disBtn = state.lastCrashPlugin
      ? `<button class="btn btn-danger" style="width:100%; margin-top:10px;" onclick="disablePluginFtp(${sid})">🛑 Отключить ${esc(state.lastCrashPlugin)} и restart</button>`
      : "";
    box.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
        <code style="font-size:11px; color:var(--muted);">${esc(res.filename || "error.log")}</code>
        ${badge}
      </div>
      <div style="font-size:13px; margin-bottom:4px;">🧩 Плагин: <code>${esc(res.plugin_name || "не определён")}</code></div>
      <div style="font-size:12px; color:#cbd5e1; margin-bottom:6px;">📌 ${esc(res.summary)}</div>
      <pre class="console-out" style="margin-top:0;">${esc(res.advice)}</pre>
      ${disBtn}
    `;
  } catch {
    showToast("Ошибка соединения");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🔎 Проверить логи по FTP"; }
  }
}

function disablePluginFtp(sid) {
  const plg = state.lastCrashPlugin;
  if (!plg) return;
  askConfirm(`Отключить плагин «${plg}» в plugins.ini по FTP и отправить restart?`, async () => {
    haptic("medium");
    showToast("Отключаю плагин...");
    const res = await api(`/api/server/${sid}/disable-plugin`, {
      method: "POST",
      body: JSON.stringify({ plugin_name: plg })
    });
    showToast(res.message || res.error || "Готово");
  });
}

async function saveCatalogSettings(id) {
  haptic("medium");
  const payload = {
    is_public: Boolean(document.getElementById("setPublic")?.checked),
    mod_type: document.getElementById("setMod")?.value || "Public",
    description: document.getElementById("setDesc")?.value || ""
  };
  const res = await api(`/api/server/${id}/settings`, { method: "POST", body: JSON.stringify(payload) });
  showToast(res.message || res.error || "Готово");
}

async function saveAutopilotSettings(id) {
  haptic("medium");
  const payload = {
    autopilot_enabled: Boolean(document.getElementById("setApEnabled")?.checked),
    daily_digest: Boolean(document.getElementById("setDigest")?.checked),
    autopilot_min_players: Number(document.getElementById("setApMin")?.value || 5),
    autopilot_map: document.getElementById("setApMap")?.value || "de_dust2"
  };
  const res = await api(`/api/server/${id}/settings`, { method: "POST", body: JSON.stringify(payload) });
  showToast(res.message || res.error || "Готово");
  if (!res.ok && document.getElementById("setApEnabled")) {
    document.getElementById("setApEnabled").checked = false;
  }
}

async function setMaintenance(id, hours) {
  haptic("medium");
  const res = await api(`/api/server/${id}/maintenance`, { method: "POST", body: JSON.stringify({ hours }) });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    const el = document.getElementById("maintStatusText");
    if (el) {
      el.textContent = res.maint_until ? `До ${res.maint_until}` : "Выключены";
      el.style.color = res.maint_until ? "var(--gold)" : "var(--muted)";
    }
  }
}

async function addHelper(id) {
  const inp = document.getElementById("newHelperId");
  const helper_id = (inp?.value || "").trim();
  if (!helper_id) { showToast("Введите Telegram ID"); return; }
  haptic("medium");
  const res = await api(`/api/server/${id}/helpers`, { method: "POST", body: JSON.stringify({ helper_id }) });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    if (inp) inp.value = "";
    const box = document.getElementById("helpersListBox");
    if (box) box.innerHTML = renderHelpersList(res.helpers || [], id);
  }
}

async function removeHelper(id, hid) {
  haptic("medium");
  const res = await api(`/api/server/${id}/helpers/${hid}`, { method: "DELETE" });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    const box = document.getElementById("helpersListBox");
    if (box) box.innerHTML = renderHelpersList(res.helpers || [], id);
  }
}

function openSecretsModal(sid) {
  haptic("light");
  modalServerId = sid;
  switchSecretTab("rcon");
  document.getElementById("secRconPass").value = "";
  document.getElementById("secFtpPass").value = "";
  document.getElementById("secMysqlPass").value = "";
  document.getElementById("secretsModal").classList.add("open");
}

function switchSecretTab(tab) {
  document.getElementById("secTabRcon").classList.toggle("active", tab === "rcon");
  document.getElementById("secTabFtp").classList.toggle("active", tab === "ftp");
  document.getElementById("secTabMysql").classList.toggle("active", tab === "mysql");
  document.getElementById("secFormRcon").classList.toggle("hidden", tab !== "rcon");
  document.getElementById("secFormFtp").classList.toggle("hidden", tab !== "ftp");
  document.getElementById("secFormMysql").classList.toggle("hidden", tab !== "mysql");
}

async function saveSecret(type) {
  let payload = { type };
  if (type === "rcon") {
    payload.password = document.getElementById("secRconPass").value.trim();
  } else if (type === "ftp") {
    payload.host = document.getElementById("secFtpHost").value.trim();
    payload.port = Number(document.getElementById("secFtpPort").value || 21);
    payload.user = document.getElementById("secFtpUser").value.trim();
    payload.password = document.getElementById("secFtpPass").value.trim();
    payload.root = document.getElementById("secFtpRoot").value.trim() || "/cstrike";
  } else if (type === "mysql") {
    payload.host = document.getElementById("secMysqlHost").value.trim();
    payload.port = Number(document.getElementById("secMysqlPort").value || 3306);
    payload.user = document.getElementById("secMysqlUser").value.trim();
    payload.password = document.getElementById("secMysqlPass").value.trim();
    payload.db_name = document.getElementById("secMysqlDb").value.trim();
  }
  haptic("medium");
  const res = await api(`/api/server/${modalServerId}/secrets`, { method: "POST", body: JSON.stringify(payload) });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    closeModal("secretsModal");
    openServer(modalServerId, "manage");
  }
}

function wipeSecrets(id) {
  askConfirm("Стереть все сохранённые пароли (RCON, FTP, MySQL) для этого сервера?", async () => {
    const res = await api(`/api/server/${id}/secrets`, { method: "POST", body: JSON.stringify({ type: "wipe" }) });
    showToast(res.message || res.error || "Готово");
    if (res.ok) openServer(id, "manage");
  });
}

function deleteServer(id) {
  askConfirm("Удалить сервер из бота вместе со всей историей онлайна?", async () => {
    const res = await api(`/api/server/${id}`, { method: "DELETE" });
    showToast(res.message || res.error || "Готово");
    if (res.ok) switchNav("my");
  });
}

// ==============================================================================
// 9. ГОЛОСОВАНИЕ, ИЗБРАННОЕ И МОДАЛКИ ИГРОКОВ
// ==============================================================================

async function voteServer(id) {
  haptic("medium");
  const res = await api(`/api/server/${id}/vote`, { method: "POST" });
  showToast(res.message || res.error || "Готово");
  if (res.ok) {
    const b = document.getElementById("voteBtn");
    if (b) b.textContent = `👍 Голосовать (${res.votes_total})`;
  }
}

async function toggleFav(id) {
  haptic("light");
  const res = await api(`/api/server/${id}/favorite`, { method: "POST" });
  if (res.ok) {
    const b = document.getElementById("favBtn");
    if (b) b.textContent = res.is_favorite ? "💔 Избр." : "⭐ Избр.";
    showToast(res.is_favorite ? "Добавлено в избранное ⭐" : "Убрано из избранного");
  } else {
    showToast(res.error || "Ошибка");
  }
}

function openMapModal(sid) {
  modalServerId = sid;
  document.getElementById("mapModalGrid").innerHTML = (state.quickMaps || []).map(m =>
    `<button class="btn btn-tac" onclick="pickMap('${esc(m)}')">${esc(m)}</button>`
  ).join("");
  document.getElementById("customMapInput").value = "";
  document.getElementById("mapModal").classList.add("open");
}

async function pickMap(mapName) {
  closeModal("mapModal");
  await runRcon(modalServerId, { action: "changelevel", map: mapName });
}

async function sendCustomMap() {
  const val = document.getElementById("customMapInput").value.trim();
  if (!val) return;
  closeModal("mapModal");
  await runRcon(modalServerId, { action: "changelevel", map: val });
}

async function openRadarModal(sid) {
  haptic("light");
  modalServerId = sid;
  document.getElementById("radarCustomMap").value = "";
  document.getElementById("radarModal").classList.add("open");
  renderServerRadars(state.currentRadars || []);
  await refreshServerRadars(sid);
}

function renderServerRadars(items) {
  const box = document.getElementById("serverRadarsBox");
  if (!box) return;
  if (!items || !items.length) {
    box.innerHTML = `<div style="font-size:12px; color:var(--muted);">Активных радаров на этом сервере пока нет.</div>`;
    return;
  }
  box.innerHTML = items.map(r => {
    const lbl = r.alert_type === "players" ? `👥 Онлайн ≥ ${r.target_value}` : `🗺 Карта «${r.target_value}»`;
    return `
      <div class="radar-item">
        <span style="font-size:12px;">${esc(lbl)}</span>
        <button class="btn btn-sm btn-danger" onclick="deleteRadar(${r.id}, true)">🗑</button>
      </div>
    `;
  }).join("");
}

async function refreshServerRadars(sid) {
  try {
    const res = await api(`/api/radars?server_id=${sid}`);
    if (res.ok) {
      state.currentRadars = res.items || [];
      renderServerRadars(state.currentRadars);
    }
  } catch {}
}

async function addRadar(alertType, targetValue) {
  haptic("medium");
  const val = String(targetValue || "").trim();
  if (!val) { showToast("Укажите значение для радара"); return; }
  try {
    const res = await api("/api/radars", {
      method: "POST",
      body: JSON.stringify({ server_id: modalServerId, alert_type: alertType, target_value: val })
    });
    showToast(res.message || res.error || "Готово");
    if (res.ok) {
      document.getElementById("radarCustomMap").value = "";
      state.currentRadars = res.items || [];
      renderServerRadars(state.currentRadars);
    }
  } catch {
    showToast("Ошибка сети");
  }
}

function addCustomRadarMap() {
  const val = document.getElementById("radarCustomMap").value.trim();
  if (!val) { showToast("Введите название карты"); return; }
  addRadar("map", val);
}

function openTicketModal(sid) {
  haptic("light");
  modalServerId = sid;
  state.ticketTopic = "unban";
  document.querySelectorAll("#ticketTopics .btn-topic").forEach(b => {
    b.classList.toggle("active", b.dataset.topic === "unban");
  });
  document.getElementById("ticketText").value = "";
  document.getElementById("ticketModal").classList.add("open");
}

function selectTopic(el) {
  haptic("light");
  state.ticketTopic = el.dataset.topic || "unban";
  document.querySelectorAll("#ticketTopics .btn-topic").forEach(b => b.classList.toggle("active", b === el));
}

async function submitTicket() {
  const text = document.getElementById("ticketText").value.trim();
  if (text.length < 3) { showToast("Опишите обращение чуть подробнее"); return; }
  const btn = document.getElementById("ticketSendBtn");
  if (btn) btn.disabled = true;
  haptic("medium");
  try {
    const res = await api(`/api/server/${modalServerId}/ticket`, {
      method: "POST",
      body: JSON.stringify({ topic_key: state.ticketTopic, text })
    });
    showToast(res.message || res.error || "Отправлено");
    if (res.ok) closeModal("ticketModal");
  } catch {
    showToast("Ошибка отправки заявки");
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ==============================================================================
// СТАРТ, ФИЛЬТРЫ И ДИПЛИНКИ
// ==============================================================================

document.querySelectorAll("#tabChips .chip").forEach(btn => {
  btn.onclick = () => {
    haptic("light");
    state.tab = btn.dataset.tab;
    document.querySelectorAll("#tabChips .chip").forEach(x => x.classList.toggle("active", x === btn));
    loadCatalog();
  };
});

let searchTimer = null;
document.getElementById("searchInput").addEventListener("input", e => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.search = e.target.value.trim();
    loadCatalog();
  }, 300);
});

function bootApp() {
  const params = new URLSearchParams(window.location.search);
  const startParam = tg?.initDataUnsafe?.start_param || "";

  let targetSrv = params.get("srv") || params.get("shop") || "";
  if (!targetSrv && /^(srv|shop)_(\d+)$/.test(startParam)) {
    targetSrv = startParam.split("_")[1];
  }

  if (targetSrv && /^\d+$/.test(targetSrv)) {
    openServer(Number(targetSrv));
    return;
  }

  const targetTab = params.get("tab") || startParam;
  if (["catalog", "favs", "my", "tools", "profile"].includes(targetTab)) {
    switchNav(targetTab);
    return;
  }

  loadCatalog();
}

bootApp();