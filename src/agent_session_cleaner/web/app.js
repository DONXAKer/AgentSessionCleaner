(() => {
  const queryToken = new URLSearchParams(location.search).get("token");
  if (queryToken) {
    sessionStorage.setItem("cleaner-token", queryToken);
    history.replaceState({}, "", "/");
  }
  const token = sessionStorage.getItem("cleaner-token") || "";
  const state = {
    tab: "sessions", offset: 0, request: 0,
    scan: null,
    sessions: [],
    selectableIds: [],
    scanning: false,
    canDelete: false,
    priority: "",
    sortKey: "updated",
    descending: true,
    agents: [],
    selectedSessions: new Set(),
    selectedCandidates: new Set(),
    tempIds: new Set(),
    previewToken: null,
    detailsSessionId: null,
    detailRequest: 0,
    detailLoading: false,
    refreshing: false,
    polling: null,
  };
  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]);
  const formatBytes = (bytes) => {
    if (!bytes) return "0 Б";
    const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
    const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
    return `${(bytes / 1024 ** index).toFixed(index ? 1 : 0)} ${units[index]}`;
  };
  const formatDate = (value) => value ? new Intl.DateTimeFormat("ru", {dateStyle: "medium", timeStyle: "short"}).format(new Date(value)) : "—";
  const baseName = (path) => path.replaceAll(String.fromCharCode(92), "/").split("/").filter(Boolean).pop() || path;

  function toast(message) {
    $("toast").textContent = message;
    $("toast").hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { $("toast").hidden = true; }, 5000);
  }

  async function api(path, options = {}) {
    const response = await fetch(path, {
      ...options,
      headers: {"Content-Type": "application/json", "X-Cleaner-Token": token, ...(options.headers || {})},
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = typeof body.detail === "string" ? body.detail : body.detail?.message || `Ошибка HTTP ${response.status}`;
      if (body.detail?.code === "scan_changed") {
        $("options-dialog").close();
        closePreview();
        closeDrawer();
        $("clear-selection").click();
        state.canDelete = false;
        state.offset = 0;
        toast(detail);
        await loadSessions(null);
      }
      throw new Error(detail);
    }
    return body;
  }

  function setScanState(text, running = false) {
    $("scan-progress").hidden = !running;
    $("scan-agents").hidden = !running || independentTab();
    $("scan-state").textContent = text;
    $("scan-button").disabled = running;
    $("scan-button").textContent = running ? "Сканирование…" : "Сканировать";
  }

  function tableMessage(message, loading = true) {
    $("table-message").textContent = message;
    $("table-message").classList.toggle("loading", loading);
    $("table-status").hidden = !message;
    $("sessions-body").hidden = Boolean(message);
    $("sessions-body").setAttribute("aria-busy", String(Boolean(message && loading)));
    $("table-meta").hidden = Boolean(message);
    $("empty-state").hidden = Boolean(message) || state.sessions.length > 0;
    if (message) {
      $("all").checked = $("all").indeterminate = false;
      $("all").disabled = true;
      $("pager").hidden = true;
    }
  }

  function independentTab() {
    return ["library", "history", "settings"].includes(state.tab);
  }

  function scanError(message) {
    state.scanning = false;
    state.canDelete = false;
    setScanState(message);
    tableMessage(message, false);
    if (state.tab !== "sessions" && !independentTab()) $("extra").textContent = message;
  }

  function progressHeader(count, label = "", spinning = true) {
    $("scan-progress").hidden = false;
    $("scan-spinner").hidden = !spinning;
    $("eta").parentElement.hidden=!spinning || !state.scanning;
    if ($("scan-count").textContent !== count) $("scan-count").textContent = count;
    if ($("scan-stage").textContent !== label) $("scan-stage").textContent = label;
    if (!spinning) $("scan-bar").replaceChildren();
  }

  function scanning(progress = state.scan?.progress) {
    state.scanning = true;
    state.canDelete = false;
    $("preview-button").disabled = $("permanent").disabled = true;
    const {stage, current, agents = {}} = progress || {};
    const entries = Object.entries(agents);
    const found = entries.reduce((sum, [, a]) => sum + a.found, 0);
    const done = entries.reduce((sum, [, a]) => sum + a.processed, 0);
    const analyzing = stage === "analysis" || stage === "saving";
    const index = entries.findIndex(([name]) => name === current);
    const label = {
      processes: "Проверяем активные процессы",
      discovery: `Ищем сессии · ${current} · провайдер ${index + 1} из ${entries.length}`,
      recovery: "Проверяем остатки прошлых очисток",
      analysis: `Читаем журналы · ${current}`,
      saving: "Сохраняем результаты",
    }[stage] || "Начинаем сканирование";
    const count = analyzing ? `Обработано ${done} из ${found} сессий` : `Найдено сессий · ${found}`;
    setScanState(label, true);
    $("agent-cards").innerHTML = "";
    const rows = entries.filter(([name, a]) => a.found || a.error || name === current);
    progressHeader(count, label);
    workspace.progress(progress);
    $("scan-bar").innerHTML = analyzing && found
      ? `<progress aria-label="Обработано сессий" max="${found}" value="${done}"></progress>` : "";
    $("scan-agents").innerHTML = rows.map(([name, a]) => `
        <div class="${name === current ? "current" : ""}">
          <span>${esc(name)}${a.error ? ' <span class="agent-error">Ошибка</span>' : ""}</span>
          <span>${analyzing ? a.processed + " из " : ""}${a.found}</span>
        </div>`).join("");
    if (state.tab === "sessions" && !state.sessions.length) tableMessage("Обновляем список сессий… " + count);
    if (state.tab !== "sessions" && !independentTab()) $("extra").textContent = "Обновляем данные…";
  }

  async function startScan(provider = "") {
    if (state.scanning) return;
    clearTimeout(state.polling);
    clearTimeout(timer);
    if (!independentTab()) ++state.request;
    $("clear-selection").click();
    state.offset = 0;
    closeDrawer();
    state.priority = "";
    scanning(null);
    try {
      const scan = await api("/api/scans"+(typeof provider==="string" && provider ? "?provider="+encodeURIComponent(provider):""), {method: "POST", body: "{}"});
      state.scan = scan;
      if (scan.status !== "running") {
        state.scanning = false;
        if (independentTab()) return setScanState("Сканирование завершено");
        return await loadSessions(scan.id, true);
      }
      scanning(scan.progress);
      watch(scan.id);
      if (state.tab === "sessions") {
        state.refreshing = true;
        try { await loadSessions(scan.id, true); }
        finally { state.refreshing = false; }
      }
    } catch (error) {
      scanError("Не удалось запустить сканирование. " + error.message);
    }
  }

  let stream;
  async function watch(scanId) {
    if (stream?.id === scanId) return;
    stream?.controller.abort();
    const controller = new AbortController();
    stream = {id:scanId,controller};
    let timeout;
    const reset = () => {
      clearTimeout(timeout);
      timeout = setTimeout(()=>controller.abort(),5000);
    };
    reset();
    try {
      const response = await fetch("/api/scans/"+encodeURIComponent(scanId)+"/events",{
        headers:{"X-Cleaner-Token":token},signal:controller.signal
      });
      if (!response.ok || !response.body) return;
      const reader=response.body.getReader(), decoder=new TextDecoder();
      let buffer="";
      while (state.scanning && state.scan?.id===scanId) {
        const {done,value}=await reader.read();
        if (done) break;
        reset();
        buffer+=decoder.decode(value,{stream:true});
        const messages=buffer.split("\n\n");
        buffer=messages.pop();
        for (const message of messages) {
          if(message.startsWith("data: "))await receive(scanId,JSON.parse(message.slice(6)));
        }
      }
    } catch { /* The authenticated polling fallback also handles old servers. */ }
    finally {
      clearTimeout(timeout);
      controller.abort();
      if(stream?.controller===controller && state.scanning && state.scan?.id===scanId)pollScan(scanId);
    }
  }
  function pollScan(scanId) {
    clearTimeout(state.polling);
    state.polling = setTimeout(async () => {
      try {
        await receive(scanId,await api("/api/scans/"+encodeURIComponent(scanId)));
        if (state.scanning && state.scan?.id===scanId) pollScan(scanId);
      } catch (error) {
        scanError("Не удалось проверить сканирование. " + error.message);
      }
    },650);
  }
  async function receive(scanId,scan) {
        if (state.scan?.id !== scanId || !state.scanning) return;
        state.scan = scan;
        if (scan.status === "running") {
          scanning(scan.progress);

          if (state.detailsSessionId && state.detailPending && !state.detailLoading) {
            openDetails(state.detailsSessionId, state.detailKind, true);
          }
          if (state.tab === "sessions" && !state.refreshing) {
            state.refreshing = true;
            loadSessions(scanId, true).finally(()=>{state.refreshing=false;});
          }
          return;
        }
        state.scanning = false;
        if (independentTab()) {
          setScanState(scan.status.startsWith("completed") ? "Сканирование завершено" : "Сканирование прервано");
          return;
        }
        progressHeader("Обновляем список сессий…");
        await loadSessions(scan.id, true);
  }

  async function loadSessions(scanId = null, background = false) {
    const request = ++state.request;
    if (independentTab()) {
      try {
        if (state.tab !== "library") return await extra();
        pager(0);
        return await window.showLibrary({api,esc,formatBytes,toast,current:()=>state.request===request});
      } catch (error) {
        if (request === state.request) $("extra").textContent = "Не удалось загрузить раздел. " + error.message;
        return;
      }
    }
    if (state.scanning && state.tab !== "sessions") return scanning();
    if (state.tab === "sessions" && !background && !state.scanning) {
      tableMessage("Обновляем список сессий…");
      progressHeader("Загружаем список сессий…");
    }
    try {
      const params = new URLSearchParams({limit: workspace.limit(), offset: state.offset, q: $("search").value,
        older: Number($("older").value), minimum: Math.floor(Number($("minimum").value)*1048576),
        sort: state.sortKey, desc: state.descending});
      workspace.params(params);
      if (scanId) params.set("scan_id", scanId);
      for (const key of ["agent","project","status"]) {
        const value = $(key+"-filter").value;
        if (value) params.set(key, value);
      }
      const data = await api("/api/sessions?" + params);
      if (request !== state.request) return;
      if (state.scan && state.scan.id !== data.scan.id) {
        $("clear-selection").click();
        closeDrawer();
        state.priority = "";
      }
      const running = data.scan.status === "running";
      if (!running || !background || state.scan?.id !== data.scan.id) state.scan = data.scan;
      const failed = !running && !data.scan.status.startsWith("completed");
      state.scanning = running;
      state.canDelete = !!data.can_delete;
      if (failed) {
        const message = data.scan.status === "interrupted" ? "Сканирование прервано" : "Ошибка сканирования";
        scanError(message + ". Запустите его снова.");
        if (!data.fallback_scan_id || state.tab !== "sessions") return;
        progressHeader(message, "Показан предыдущий снимок. Очистка недоступна.", false);
      }
      state.total = data.total;
      state.selectableIds = running ? data.pending_ids : data.selectable_ids;
      if (!running) {
        const allowed = new Set(state.selectableIds);
        for (const id of state.selectedSessions) if (!allowed.has(id)) state.selectedSessions.delete(id);
      }
      if (state.offset && state.offset >= data.total) {
        state.offset = Math.max(0, Math.floor((data.total - 1) / workspace.limit()) * workspace.limit());
        return loadSessions(scanId, background);
      }
      state.projects = data.projects;
      state.stats = data.stats;
      state.eligible = data.eligible;
      state.sessions = data.sessions;
      state.agents = data.agents;
      if (running) {
        scanning();
        if (!background) watch(data.scan.id);
        if (state.tab !== "sessions" || !state.sessions.length) {
          updateSelection();
          return;
        }
        prioritizeVisible();
      } else if (!failed) setScanState(`Обновлено ${formatDate(data.scan.finished_at)}`);
      state.loadedBytes = data.loaded_bytes;
      workspace.summary(data);
      if (state.detailsSessionId && !running && (background || state.detailPending)) {
        openDetails(state.detailsSessionId, state.detailKind, true);
      }
      renderFilters();
      if (state.tab !== "sessions") return await extra();
      render();
    } catch (error) {
      if (request !== state.request) return;
      if (/Сканирование не найдено/.test(error.message)) {
        await startScan();
      } else {
        scanError("Не удалось загрузить сессии. " + error.message);
      }
    }
  }

  function renderFilters() {
    const agentValue = $("agent-filter").value;
    const projectValue = $("project-filter").value;
    $("agent-filter").innerHTML = `<option value="">Все агенты</option>${state.agents.map((agent) => `<option value="${esc(agent.name)}">${esc(agent.name)}</option>`).join("")}`;
    $("agent-filter").value = agentValue;
    const projects = state.projects.slice();
    if (projectValue && !projects.includes(projectValue)) projects.push(projectValue);
    $("project-filter").innerHTML = `<option value="">Все проекты</option>${projects.map((project) => `<option value="${esc(project)}">${esc(project)}</option>`).join("")}`;
    $("project-filter").value = projectValue;
  }

  function candidateMatchesPathFilter(candidate, session) {
    if (state.tab === "folders") {
      return !state.temp || state.tempIds.has(candidate.id);
    }
    if(state.tab!=="sessions")return true;
    const mode = $("path-filter").value;
    const temporary = candidate.kind === "temporary";
    if (mode === "temporary") return candidate.temporary_selectable ?? candidate.kind === "temporary";
    if (mode === "not-temporary") return !temporary;
    if (mode === "external" || mode === "project") return candidate.kind === mode;
    return true;
  }

  function render() {
    const sessions = state.sessions;
    tableMessage("");
    pager(state.total);
    $("agent-cards").innerHTML = state.scanning ? "" : state.agents.filter(a => a.count || a.error).map((agent) => `
      <article class="agent-card">
        <div class="agent-card-top"><span class="agent-name">${esc(agent.name)}${agent.read_only ? " · чтение" : ""}</span><span class="agent-count">${agent.count}</span></div>
        <div class="agent-root" title="${esc(agent.root)}">${esc(agent.root)}</div>
        ${agent.error ? `<div class="agent-error">${esc(agent.error)}</div>` : ""}
      </article>`).join("");
    $("session-count").textContent = `${sessions.length} из ${state.total} сессий`;
    $("candidate-total").textContent = `Размер журналов · ${formatBytes(state.loadedBytes)}${state.scanning ? " подсчитано" : ""}`;
    $("open-temp").disabled = !state.canDelete;
    const body = $("sessions-body");
    body.querySelectorAll(".group-row").forEach(row=>row.remove());
    const existing = new Map(Array.from(body.rows, row => [row.dataset.session, row]));
    sessions.forEach((session, index) => {
      const row = existing.get(session.id) || document.createElement("tr");
      row.dataset.session = session.id;
      existing.delete(session.id);
      const html = `

        <td class="check-cell"><input class="session-check" ${session.blocked || (!state.canDelete && !state.scanning) ? "disabled" : ""} type="checkbox" data-id="${esc(session.id)}" ${state.selectedSessions.has(session.id) ? "checked" : ""} aria-label="Выбрать сессию"></td>
        <td><button class="session-title" data-open="${esc(session.id)}" title="${esc(session.title)}">${esc(session.title)}</button><div class="session-path" title="${esc(session.cwd)}">${esc(session.cwd || "Рабочая папка неизвестна")}</div></td>
        <td><span class="agent-pill">${esc(session.agent)}</span>${session.active ? '<span class="badge">активна</span>' : ""}${session.archived ? '<span class="badge archived">архив</span>' : ""}${session.analysis === "cached" ? '<span class="badge">прошлый снимок</span>' : ""}${session.error ? `<span class="badge" title="${esc(session.error)}">⚠</span>` : ""}</td>
        <td class="number-cell">${formatDate(session.updated_at || session.created_at)}</td>
        <td class="number-cell">${session.analysis === "pending" ? spinner : formatBytes(session.storage_size)}</td>
        ${["temporary","project","external"].map(kind => folderCell(session,kind)).join("")}
        <td>${session.blocked ? esc(session.blocked) : state.canDelete ? `<button class="text-action" data-delete="${esc(session.id)}">Очистить…</button>` : ""}<button class="row-action" data-open="${esc(session.id)}" aria-label="Открыть">›</button></td>`;
      if (row.rendered !== html) {
        row.innerHTML = html;
        row.rendered = html;
      }
      row.querySelector(".session-check").checked = state.selectedSessions.has(session.id);
      if (body.rows[index] !== row) body.insertBefore(row, body.rows[index] || null);
    });
    existing.forEach(row => row.remove());
    workspace.rows();
    updateSelection();
  }

  const spinner = '<span class="pending-cell" role="status" aria-label="Подсчёт"></span>';
  function folderCell(session, kind) {
    const group = session.folder_summary?.[kind];
    const value = !group ? spinner : !group.count ? "0" :
      `<button class="text-action folder-cell" data-open="${esc(session.id)}" data-kind="${kind}">${group.count}<small>${formatBytes(group.bytes)}</small></button>`;
    return `<td class="number-cell">${value}</td>`;
  }

  function prioritizeVisible() {
    const ids = [...new Set([state.detailsSessionId, ...state.sessions.map(s => s.id)].filter(Boolean))];
    const priority = JSON.stringify(ids);
    if (priority === state.priority) return;
    state.priority = priority;
    api("/api/scans/"+encodeURIComponent(state.scan.id)+"/priority", {method:"POST",body:priority})
      .catch(() => { state.priority = ""; });
  }

  async function openDetails(sessionId, kind = null, background = false) {
    const request = ++state.detailRequest;
    state.detailKind = kind;
    state.detailsSessionId = sessionId;
    state.detailPending = state.scanning;
    state.detailLoading = true;
    if (!background) {
      const row = state.sessions.find(s => s.id === sessionId);
      if (row) renderDetails({session: row, candidates: []}, kind, true);
      else {
        $("drawer-title").textContent = sessionId;
        $("drawer-content").innerHTML = spinner + " Загружаем сессию…";
        $("drawer-backdrop").hidden = $("details-drawer").hidden = false;
      }
      $("details-drawer").scrollTop = 0;
      if (state.scanning) prioritizeVisible();
    }
    try {
      const data = await api(`/api/sessions/${encodeURIComponent(sessionId)}?scan_id=${encodeURIComponent(state.scan.id)}`);
      if (request !== state.detailRequest) return;
      state.detailPending = state.scanning && data.session.analysis !== "ready";
      renderDetails(data, kind);
    } catch (error) {
      if (request !== state.detailRequest) return;
      if (!state.scanning) {
        $("drawer-content").innerHTML = `<div class="error-box">${esc(error.message)}</div>`;
      }
    } finally {
      if (request === state.detailRequest) state.detailLoading = false;
    }
  }

  function renderDetails(data, kind, loading = false) {
    const session = data.session;
    const candidates = data.candidates.filter(c => kind ? c.kind === kind : candidateMatchesPathFilter(c, session));
    $("drawer-title").textContent = session.title;
    $("drawer-content").innerHTML = `
      <dl class="metadata-grid">
        <dt>Защита</dt><dd><button class="text-action" data-exclude="${esc(session.id)}">Исключить сессию</button>${session.cwd ? `<button class="text-action" data-exclude="${esc(session.cwd)}">Исключить проект</button>` : ""}</dd>
        <dt>Агент</dt><dd>${esc(session.agent)}</dd>
        <dt>ID</dt><dd>${esc(session.session_id)}</dd>
        <dt>Проект</dt><dd>${esc(session.cwd || "—")}</dd>
        <dt>Обновлена</dt><dd>${formatDate(session.updated_at)}</dd>
        <dt>Хранилище</dt><dd>${session.storage_paths.map(esc).join("<br>")}</dd>
        <dt>Размер</dt><dd>${session.analysis === "pending" ? spinner : formatBytes(session.storage_size)}</dd>
      </dl>
      ${session.error ? `<div class="error-box">${esc(session.error)}</div>` : ""}
      <div class="section-heading"><h3>Кандидаты на очистку</h3>${loading || session.analysis === "pending" ? "" : `<span>${candidates.length} из ${data.candidates.length}</span>`}</div>
      ${(loading || session.analysis === "pending") && !candidates.length ? `<p role="status">${spinner} ${state.scanning ? "Проверяем папки этой сессии…" : "Загружаем папки…"}</p>` : candidates.length ? candidates.map((candidate) => `
        <article class="candidate-card">
          <div class="candidate-main">
            <input class="candidate-check" type="checkbox" data-id="${esc(candidate.id)}" ${state.selectedCandidates.has(candidate.id) ? "checked" : ""} ${!state.canDelete || candidate.blocked || !candidate.exists || !candidate.is_dir ? "disabled" : ""}>
            <div class="candidate-path">${esc(candidate.path)}</div>
            <span class="badge ${esc(candidate.confidence)}">${candidate.confidence === "created" ? "создание подтверждено" : candidate.confidence === "inferred" ? "предположение" : "команда создания"}</span>
          </div>
          <div class="candidate-meta"><span>${candidate.exists ? (candidate.is_dir ? "Каталог существует" : "Сейчас это не каталог") : "Уже отсутствует"}</span><span>${formatBytes(candidate.size)}</span><span>Связанная сессия ${session.active ? "активна" : "неактивна"}</span></div>
          ${candidate.blocked ? `<div class="preview-blocked">${esc(candidate.blocked)}</div>` : ""}
          <button class="text-action" data-exclude="${esc(candidate.path)}">Исключить папку</button>
          <details class="evidence-list"><summary>Доказательства: ${candidate.evidence.length}</summary>
            ${candidate.evidence.map((item) => `<div class="evidence-item">${esc(baseName(item.source))}:${item.line} · ${esc(item.tool)}${item.timestamp ? ` · ${formatDate(item.timestamp)}` : ""}<code class="evidence-command">${esc(item.detail)}</code></div>`).join("")}
          </details>
        </article>`).join("") : `<div class="empty-state">${data.candidates.length ? "Нет папок по выбранному фильтру." : "В журнале не найдено созданных папок."}</div>`}
    `;
    workspace.drawer(session,kind,loading);
    $("drawer-backdrop").hidden = false;
    $("details-drawer").hidden = false;
  }

  function closeDrawer() {
    ++state.detailRequest;
    state.detailLoading = state.detailPending = false;
    $("drawer-backdrop").hidden = true;
    $("details-drawer").hidden = true;
    state.detailsSessionId = null;
  }

  function updateSelection() {
    workspace.selection();
    if (state.tab === "sessions" && $("table-status").hidden) {
      const page = state.sessions.filter(s => !s.blocked);

      const count = page.filter(s => state.selectedSessions.has(s.id)).length;
      $("all").disabled = !page.length || (!state.canDelete && !state.scanning);
      $("all").checked = count > 0 && count === page.length;
      $("all").indeterminate = count > 0 && count < page.length;
      const ids = state.selectableIds;
      const selected = ids.every(id => state.selectedSessions.has(id));
      $("select-filtered").hidden = !ids.length;
      $("select-filtered").textContent = selected
        ? `Снять выбор со всех страниц (${ids.length})`
        : `Выбрать все доступные на всех страницах (${ids.length})`;
    }
    const bulk = $("select-temp");
    if (bulk && state.tab === "folders" && state.temp) {
      const all = [...state.tempIds].every(id => state.selectedCandidates.has(id));
      bulk.textContent = state.tempIds.size && all
        ? "Снять выбор со всех страниц"
        : `Выбрать проверенные TEMP на всех страницах (${state.tempIds.size})`;
    }
    const sessions = state.selectedSessions.size;
    const candidates = state.selectedCandidates.size;
    $("selection-bar").hidden = sessions + candidates === 0;
    $("preview-button").disabled = $("permanent").disabled = !state.canDelete;
    $("selection-count").textContent = `Выбрано: ${sessions + candidates}`;
    $("selection-breakdown").textContent = `${sessions} сессий · ${candidates} папок`;
  }

  function showPreview(mode = "trash", only = null) {
    if (state.scanning || !state.canDelete) return;
    const selection = {
      mode, scan_id: state.scan.id,
      temporary_only: state.tab === "folders" ? !!state.temp
        : state.tab==="sessions" && !only && !state.selectedSessions.size && $("path-filter").value === "temporary",
      session_ids: only ? [only] : [...state.selectedSessions],
      candidate_ids: only ? [] : [...state.selectedCandidates],
    };
    window.chooseCleanup({api, esc, formatBytes, selection, preview, kind:state.tab==="sessions"?$("path-filter").value:""});
  }

  async function preview(selection) {
    try {
      const data = await api("/api/deletions/preview", {
        method: "POST",
        body: JSON.stringify(selection),
      });
      state.previewToken = data.token;
      state.mode = data.mode;
      const permanent = data.mode === "permanent";
      $("trash-label").hidden = permanent;
      $("permanent-label").hidden = !permanent;
      $("word").value = "";
      $("execute-button").textContent = permanent ? "Удалить навсегда" : "Перенести в корзину";
      document.querySelector(".modal-header .eyebrow").textContent = $("execute-button").textContent;
      $("preview-content").innerHTML = `
        <div class="preview-summary"><span>Доступно объектов · ${data.items.filter(i=>!i.blocked).length}</span><strong>${formatBytes(data.total_size)}</strong></div>
        ${data.items.map((item) => `
          <div class="preview-item">
            <span class="agent-pill">${item.type === "session" ? "сессия" : "папка"}</span>
            <div><div class="preview-path">${esc(item.path)}</div>${item.blocked ? `<div class="preview-blocked">${esc(item.blocked)}</div>` : ""}</div>
            <span>${formatBytes(item.size)}</span>
          </div>`).join("")}
        ${data.duplicates.length ? `<div class="duplicate-list">Вложенные дубли исключены: ${data.duplicates.map((item) => esc(item.path)).join("<br>")}</div>` : ""}
      `;
      $("confirm-area").hidden = !data.items.some((item) => !item.blocked);
      $("confirm-delete").checked = false;
      $("execute-button").disabled = true;
      $("preview-modal").hidden = false;
      document.querySelector(".modal").scrollTop = 0;
    } catch (error) { toast(error.message); }
  }

  function closePreview() { $("preview-modal").hidden = true; }

  async function executeDeletion() {
    $("execute-button").disabled = true;
    try {
      const result = await api("/api/deletions", {method: "POST", body: JSON.stringify({token: state.previewToken, confirmation: $("word").value})});
      $("confirm-area").hidden = true;
      $("preview-content").innerHTML = `
        <div class="preview-summary"><span>Операция завершена</span><strong>${result.items.filter((item) => item.status === "success").length} успешно</strong></div>
        ${result.items.map((item) => `
          <div class="preview-item">
            <span class="result-${esc(item.status)}">${esc(item.status)}</span>
            <div><div class="preview-path">${esc(item.path)}</div>${item.error ? `<div class="preview-blocked">${esc(item.error)}</div>` : ""}${item.backup_path ? `<div class="candidate-meta">Резервная копия: ${esc(item.backup_path)}</div>` : ""}</div>
            <span>${item.item_type === "session" ? "сессия" : "папка"}</span>
          </div>`).join("")}
      `;
      state.selectedSessions.clear();
      state.selectedCandidates.clear();
      updateSelection();
      closeDrawer();
      state.offset = 0;
      await startScan();
    } catch (error) {
      toast(error.message);
      $("execute-button").disabled = true;
    }
  }

  $("scan-button").addEventListener("click", startScan);
  function refresh() { state.offset = 0; loadSessions(); }
  function filterChanged(event) {
    clearTimeout(timer);
    // A changed scope must not leave hidden sessions in a destructive selection.
    $("clear-selection").click();
    tableMessage("Обновляем список сессий…");
    updateSelection();
    ++state.request;
    if (event.target.id === "search") timer = setTimeout(refresh, 220);
    else refresh();
  }
  ["agent-filter","project-filter","status-filter","older","minimum","path-filter","group","pagesize"].forEach(id => $(id).addEventListener("change", filterChanged));
  const sortButtons = Array.from($("session-columns").querySelectorAll("[data-sort]"));
  function sortValue(key, desc) {
    if (key === "updated" && !desc) return "old";
    return desc ? key : key + "-asc";
  }
  function updateSort(key, desc) {
    state.sortKey = key;
    state.descending = desc;
    $("sort").value = sortValue(key, desc);
    try { localStorage.setItem("asc-sort",$("sort").value); } catch {}
    persistSort?.();
    for (const button of sortButtons) {
      button.closest("th").removeAttribute("aria-sort");
      delete button.dataset.direction;
    }
    const selected = sortButtons.find(button => button.dataset.sort === key);
    selected.dataset.direction = desc ? "desc" : "asc";
    selected.closest("th").setAttribute("aria-sort", desc ? "descending" : "ascending");

  }
  for (const button of sortButtons) {
    const key = button.dataset.sort;
    const column = button.closest("th").querySelector("button").textContent;
    const metric = key.endsWith("_bytes") ? " · объём" : key.endsWith("_count") ? " · количество" : "";
    button.title = column + metric;
    button.setAttribute("aria-label", "Сортировать: " + button.title);
    for (const desc of [true, false]) {
      const label = key === "updated" ? (desc ? "Сначала новые" : "Сначала старые")
        : button.title + (desc ? " ↓" : " ↑");
      $("sort").add(new Option(label, sortValue(key, desc)));
    }
    button.onclick = () => {
      const desc = key === state.sortKey ? !state.descending : !["title", "agent"].includes(key);
      updateSort(key, desc);
      refresh();
    };
  }
  let savedSort, persistSort, savedView;
  try {savedView=JSON.parse($("table-view").textContent);} catch {}
  try {savedSort=savedView?.sort||localStorage.getItem("asc-sort");} catch {}
  updateSort("updated", true);
  $("sort").onchange = () => {
    const value = $("sort").value;
    updateSort(value === "old" ? "updated" : value.replace(/-asc$/, ""), value !== "old" && !value.endsWith("-asc"));
    refresh();
  };
  $("path-filter").addEventListener("change", () => {
    $("clear-selection").click();
    if (state.detailsSessionId) openDetails(state.detailsSessionId);
  });
  let timer;
  $("search").addEventListener("input", filterChanged);
  $("sessions-body").addEventListener("click", (event) => {
    if (event.target.dataset.delete) return showPreview("trash", event.target.dataset.delete);
    const opener = event.target.closest("[data-open]");
    if (opener) return openDetails(opener.dataset.open, opener.dataset.kind);
    if (event.target.closest(".check-cell,button,input") || window.getSelection()?.toString()) return;
    const row = event.target.closest("tr[data-session]");
    if (row) openDetails(row.dataset.session);
  });
  $("sessions-body").addEventListener("change", (event) => {
    if (!event.target.classList.contains("session-check")) return;
    event.target.checked ? state.selectedSessions.add(event.target.dataset.id) : state.selectedSessions.delete(event.target.dataset.id);
    updateSelection();
  });
  $("drawer-content").addEventListener("change", (event) => {
    if (!event.target.classList.contains("candidate-check")) return;
    event.target.checked ? state.selectedCandidates.add(event.target.dataset.id) : state.selectedCandidates.delete(event.target.dataset.id);
    updateSelection();
  });
  $("close-drawer").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", closeDrawer);
  $("clear-selection").addEventListener("click", () => {
    $("all").checked = false;
    state.selectedSessions.clear();
    state.selectedCandidates.clear();
    document.querySelectorAll(".session-check,.candidate-check").forEach((item) => { item.checked = false; });
    updateSelection();
  });
  $("preview-button").onclick = () => showPreview();
  $("permanent").onclick = () => showPreview("permanent");
  $("word").oninput = () => { $("execute-button").disabled = $("word").value !== "УДАЛИТЬ"; };
  $("close-preview").addEventListener("click", closePreview);
  $("confirm-delete").addEventListener("change", (event) => { $("execute-button").disabled = !event.target.checked; });
  $("execute-button").addEventListener("click", executeDeletion);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") { closeDrawer(); closePreview(); } });

  function pager(total) {
    $("pager").hidden = total <= workspace.limit();
    $("page").textContent = Math.floor(state.offset/workspace.limit())+1 + " / " + Math.ceil(total/workspace.limit());
    $("prev").disabled = !state.offset;
    $("next").disabled = state.offset+workspace.limit() >= total;
  }
  $("prev").onclick = () => {state.offset = Math.max(0,state.offset-workspace.limit()); loadSessions();};
  $("next").onclick = () => {state.offset += workspace.limit(); loadSessions();};
  function selectSessions(ids, checked) {
    for (const id of ids) {
      if (checked) state.selectedSessions.add(id);
      else state.selectedSessions.delete(id);
    }
    document.querySelectorAll(".session-check").forEach(box => {
      box.checked = state.selectedSessions.has(box.dataset.id);
    });
    updateSelection();
  }
  $("all").onchange = () => {
    selectSessions(state.sessions.filter(s => !s.blocked).map(s => s.id), $("all").checked);
  };
  $("select-filtered").onclick = () => {
    const ids = state.selectableIds;
    selectSessions(ids, !ids.every(id => state.selectedSessions.has(id)));
  };
  $("open-temp").onclick = () => {
    state.temp = true;
    state.folderSearch = "";
    document.querySelector('#nav [data-tab="folders"]').click();
  };
  $("nav").onclick = e => {
    if (!e.target.dataset.tab) return;
    clearTimeout(timer);
    $("clear-selection").click();
    closeDrawer();
    state.tab = e.target.dataset.tab;
    document.querySelector("#nav [aria-current]").removeAttribute("aria-current");
    e.target.setAttribute("aria-current","page");
    document.querySelector("h1").textContent = e.target.textContent;
    $("scan-button").hidden = state.tab === "library";
    $("scan-progress").hidden = !state.scanning;
    $("scan-agents").hidden = !state.scanning || independentTab();
    const sessions = state.tab === "sessions";
    $("dashboard").hidden = $("agent-cards").hidden = $("sessions").hidden = document.querySelector(".subtitle").hidden = !sessions;
    $("extra").hidden = sessions;
    $("extra").textContent = "Загрузка…";
    refresh();
  };
  async function extra() {
    const panel = $("extra"), request = state.request;
    pager(0);
    if (state.tab === "recommendations") return workspace.recommendations(panel,request);
    if (state.tab === "overview") {
      const total = state.stats.reduce((n,a)=>n+a.bytes,0);
      panel.innerHTML = `<h2>${formatBytes(total)} в файлах сессий</h2><p>Журналы без предварительных блокировок · ${formatBytes(state.eligible)}. Общие базы агентов не входят в объём.</p>` +
        state.stats.map(a=>`<article><b>${esc(a.agent)} · ${formatBytes(a.bytes)}</b>
        <small>${a.sessions} сессий · ${a.active} активных</small>
        <progress max="${total||1}" value="${a.bytes}"></progress></article>`).join("");
    } else if (state.tab === "folders") {
      panel.textContent = "Проверяем папки и их содержимое…";
      const query = new URLSearchParams({scan_id:state.scan.id,offset:state.offset,q:state.folderSearch||"",temporary:!!state.temp});
      const data = await api("/api/folders?"+query);
      if (request !== state.request) return;
      state.tempIds = new Set(data.selectable_ids);
      if (state.temp) {
        for (const id of state.selectedCandidates) {
          if (!data.manual_ids?.includes(id) && !state.tempIds.has(id)) state.selectedCandidates.delete(id);
        }
      }
      pager(data.total);
      panel.innerHTML = `<h3>${data.total} папок · ${formatBytes(data.size)} без вложенных дублей</h3>
        <p>${state.temp ? "Только доступные папки в системных временных каталогах. Проекты и обнаруженные исходники исключены. Журналы сессий сохранятся." : "Проверьте содержимое вручную. Папки могли существовать до начала сессии."}</p>
        <div class="folder-tools">
        <input id="folder-search" type="search" placeholder="Поиск по пути" value="${esc(state.folderSearch||"")}">
        <label><input id="temp" type="checkbox" ${state.temp?"checked":""}> Только временные</label>
        ${state.temp ? `<button id="select-temp" class="button ghost" ${state.tempIds.size ? "" : "disabled"}></button>` : ""}
        </div>` +
        data.folders.map(f=>`<article><label><input type="checkbox" class="candidate-check" data-id="${esc(f.id)}"
        ${f.blocked?"disabled":""} ${state.selectedCandidates.has(f.id)?"checked":""}> ${esc(f.path)} · ${formatBytes(f.size)} ${f.confidence==="inferred"?"· создание не подтверждено":""} ${f.kind === "external" ? '<span class="badge">вне проекта и TEMP</span>' : ""}</label>
        ${f.blocked ? `<div class="preview-blocked">${esc(f.blocked)}</div>` : ""}
        <details><summary>Связанные сессии · ${f.sessions.length}</summary>${f.sessions.map(id=>`<button class="text-action" data-open="${esc(id)}">${esc(id)}</button>`).join("")}</details>
        <button class="text-action" data-exclude="${esc(f.path)}">Исключить</button></article>`).join("");
      const resetFolders = () => {
        $("clear-selection").click();
        panel.textContent = "Проверяем папки и их содержимое…";
        refresh();
      };
      $("folder-search").oninput = () => $("clear-selection").click();
      $("folder-search").onchange = e => { state.folderSearch = e.target.value; resetFolders(); };
      $("temp").onchange = e => { state.temp = e.target.checked; resetFolders(); };
      if (state.temp) $("select-temp").onclick = () => {
        const all = [...state.tempIds].every(id => state.selectedCandidates.has(id));
        $("clear-selection").click();
        if (!all) state.selectedCandidates = new Set(state.tempIds);
        document.querySelectorAll("#extra .candidate-check").forEach(box => {
          box.checked = state.selectedCandidates.has(box.dataset.id);
        });
        updateSelection();
      };
      updateSelection();
    } else if (state.tab === "history") {
      const batches = await api("/api/history");
      if (request !== state.request) return;
      panel.innerHTML = batches.map(b=>`<article><button class="text-action" data-batch="${esc(b.id)}">
        ${formatDate(b.created_at)} · ${b.mode==="permanent"?"Навсегда":"Корзина"} · ${esc(b.status)}</button>
        <div></div></article>`).join("") || "Выполненных операций пока нет";
    } else {
      const {config, cache, agents} = await api("/api/settings");
      if (request !== state.request) return;
      panel.innerHTML = `<h3>Хранилище</h3><p>${esc(cache.database)} · кеш ${formatBytes(cache.bytes)}</p>
        <label><input id="cache-enabled" type="checkbox" ${config.cache_enabled?"checked":""}> Кешировать события журналов</label>
        <label>Снимков для хранения <input type="number" min="1" max="100" id="retain" value="${config.retain}"></label>
        <label>Исключения · ID сессии или абсолютный путь, по одному в строке
        <textarea rows="4" id="excluded">${esc(config.excluded.join("\n"))}</textarea></label>
        <h3>Агенты</h3><p>Изменения путей и списка агентов применятся после перезапуска и сканирования.</p>
        ${agents.map(a=>`<label><input type="checkbox" id="enable-${a}" ${config.disabled.includes(a)?"":"checked"}> ${a}
          <input id="root-${a}" placeholder="Стандартный путь" value="${esc(config.roots[a]||"")}"></label>`).join("")}
        <button id="save" class="button primary">Сохранить</button>`;
      workspace.settings(panel,config);
      $("save").onclick = async () => {
        config.cache_enabled = $("cache-enabled").checked;
        config.keep_last = Number($("keep-last").value);
        config.retain = Number($("retain").value);
        config.excluded = $("excluded").value.split("\n").map(v=>v.trim()).filter(Boolean);
        config.disabled = agents.filter(a=>!$("enable-"+a).checked);
        config.roots = Object.fromEntries(agents.map(a=>[a,$("root-"+a).value.trim()]).filter(r=>r[1]));
        try {
          await api("/api/settings",{method:"PUT",body:JSON.stringify(config)});
          toast("Настройки сохранены");
        } catch(e) {toast(e.message);}
      };
    }
  }
  $("extra").onchange = e => {
    if (!e.target.matches(".candidate-check")) return;
    const id = e.target.dataset.id;
    e.target.checked ? state.selectedCandidates.add(id) : state.selectedCandidates.delete(id);
    updateSelection();
  };
  document.addEventListener("click", async e=>{
    const {exclude,batch,open} = e.target.dataset;
    try {
      if (exclude) {
        const {config} = await api("/api/settings");
        config.excluded = [...new Set([...config.excluded,exclude])];
        await api("/api/settings",{method:"PUT",body:JSON.stringify(config)});
        workspace.invalidate(); closeDrawer(); $("clear-selection").click(); refresh(); toast("Добавлено в исключения");
      }
      if (batch) {
        const result = await api("/api/deletions/"+batch);
        e.target.nextElementSibling.innerHTML = result.items.map(i=>`<p>${esc(i.path)} · ${esc(i.status)} ${esc(i.error||"")} ${esc(i.backup_path||"")}</p>`).join("");
      }
      if (open && state.tab==="folders") openDetails(open);
    } catch(error) {toast(error.message);}
  });
  if([...$("sort").options].some(o=>o.value===savedSort)){
    updateSort(savedSort==="old"?"updated":savedSort.replace(/-asc$/,""),savedSort!=="old"&&!savedSort.endsWith("-asc"));
  }
  const workspace = window.createWorkspace({savedView,state,token,$,esc,api,toast,formatBytes,filterChanged,openDetails,startScan,updateSelection,refresh});
  persistSort=workspace.save;
  if (!token) {
    setScanState("Откройте адрес с токеном из терминала");
    toast("Для доступа нужен адрес с токеном из терминала");
  } else {
    loadSessions();
  }
})();
