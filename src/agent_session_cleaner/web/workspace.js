window.createWorkspace = ({
  savedView,
  state,
  token,
  $,
  esc,
  api,
  toast,
  formatBytes: bytes,
  filterChanged,
  openDetails,
  startScan,
  updateSelection,
  refresh,
}) => {
  const dialog = $("workspace-dialog");
  const show = (html) => {
    dialog.innerHTML = '<button class="icon-button" aria-label="Закрыть">×</button>' + html;
    dialog.firstChild.onclick = () => dialog.close();
    if (!dialog.open) dialog.showModal();
  };
  const action = (fn) => async (e) => {
    try {
      await fn(e);
    } catch (error) {
      toast(error.message);
    }
  };
  const auth = { "X-Cleaner-Token": token };
  const scan = () => encodeURIComponent(state.scan.id);
  const download = (name, blob) => {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  };
  const json = (name, data) =>
    download(name + ".json", new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  const copy = async (value) => {
    await navigator.clipboard.writeText(value);
    toast("Скопировано");
  };
  const storageKey = "asc-view-v1";
  let prefs = {};
  try {
    prefs = JSON.parse(localStorage.getItem(storageKey)) || {};
  } catch {}
  if (savedView) prefs = savedView;
  let saving = Promise.resolve(),
    revision = 0;
  const columns = ["", "Сессия", "Агент", "Дата", "Журнал", "Временные", "В проекте", "Вне проекта", ""];
  const order = prefs.order || [1, 2, 3, 4, 5, 6, 7];
  const hidden = prefs.hidden || {},
    widths = prefs.widths || {};
  $("pagesize").value = prefs.size || 50;
  $("group").value = prefs.group || "";
  const media = window.matchMedia?.("(prefers-color-scheme: dark)");
  function theme() {
    document.documentElement.classList.toggle(
      "dark",
      prefs.theme === "dark" || (!prefs.theme && !!media?.matches),
    );
    document.body.classList.toggle("compact", !!prefs.compact);
  }
  media?.addEventListener("change", theme);
  theme();
  function save() {
    theme();
    Object.assign(prefs, { order, hidden, widths, size: $("pagesize").value, group: $("group").value });
    prefs.sort = $("sort").value;
    const body = JSON.stringify(prefs);
    try {
      localStorage.setItem(storageKey, body);
    } catch {}
    const current = ++revision;
    if (token)
      saving = saving
        .then(() => current === revision && api("/api/view", { method: "PUT", body, keepalive: true }))
        .catch(() => toast("Не удалось сохранить вид таблицы"));
  }
  $("pagesize").onchange = $("group").onchange = save;
  function arrange(row) {
    const cells = [];
    [...row.cells].forEach((cell, index) => {
      cell.dataset.col ??= index;
      cells[cell.dataset.col] = cell;
    });
    [0, ...order, 8].forEach((n, index) => {
      const cell = cells[n];
      cell.hidden = !!hidden[n];
      if (widths[n]) cell.style.width = cell.style.minWidth = widths[n] + "px";
      if (row.cells[index] !== cell) row.insertBefore(cell, row.cells[index]);
    });
  }
  const arrangeAll = () =>
    document.querySelectorAll("#session-columns tr,#sessions-body tr[data-session]").forEach(arrange);
  arrangeAll();
  $("appearance").onclick = () => {
    show(`<h2>Вид таблицы</h2><div class="tools"><select id="theme" aria-label="Тема"><option value="">Системная тема</option><option value="light">Светлая</option><option value="dark">Тёмная</option></select>
    <label><input id="compact" type="checkbox" ${prefs.compact ? "checked" : ""}> Компактно</label></div>
    ${order
      .map(
        (
          n,
          i,
        ) => `<div class="tools"><label><input type="checkbox" data-show="${n}" ${hidden[n] ? "" : "checked"} ${n === 1 ? "disabled" : ""}> ${columns[n]}</label>
    <input type="range" min="90" max="550" aria-label="Ширина ${columns[n]}" data-width="${n}" value="${widths[n] || 150}">
    <button class="button ghost" data-up="${i}" ${i ? "" : "disabled"} aria-label="Сдвинуть влево">←</button></div>`,
      )
      .join("")}`);
    $("theme").value = prefs.theme || "";
    $("theme").onchange = (e) => {
      prefs.theme = e.target.value;
      save();
    };
    $("compact").onchange = (e) => {
      prefs.compact = e.target.checked;
      save();
    };
    dialog.querySelectorAll("[data-show]").forEach(
      (b) =>
        (b.onchange = () => {
          hidden[b.dataset.show] = !b.checked;
          save();
          arrangeAll();
        }),
    );
    dialog.querySelectorAll("[data-width]").forEach(
      (b) =>
        (b.oninput = () => {
          widths[b.dataset.width] = Number(b.value);
          save();
          arrangeAll();
        }),
    );
    dialog.querySelectorAll("[data-up]").forEach(
      (b) =>
        (b.onclick = () => {
          const i = Number(b.dataset.up);
          order.splice(i - 1, 0, ...order.splice(i, 1));
          save();
          arrangeAll();
          $("appearance").click();
        }),
    );
  };
  let quick = "";
  const filters = {
    "": "Все",
    temp: "Есть TEMP",
    large: "От 1 ГБ",
    old: "Старше 30 дней",
    inactive: "Неактивные",
    missing: "Без проекта",
    errors: "Ошибки",
  };
  $("quick").innerHTML = Object.entries(filters)
    .map(
      ([v, label]) => `<button class="text-action" data-quick="${v}" aria-pressed="${!v}">${label}</button>`,
    )
    .join("");
  $("quick").onclick = (e) => {
    if (!e.target.matches("button")) return;
    if (quick === "temp") $("path-filter").value = "";
    quick = e.target.dataset.quick;
    for (const b of $("quick").children) b.setAttribute("aria-pressed", b === e.target);
    if (quick === "temp") $("path-filter").value = "temporary";
    if (!quick)
      for (const id of [
        "search",
        "agent-filter",
        "project-filter",
        "status-filter",
        "path-filter",
        "older",
        "minimum",
      ])
        $(id).value = "";
    filterChanged(e);
  };
  $("path-filter").addEventListener(
    "change",
    () => {
      if (quick === "temp") {
        quick = "";
        for (const b of $("quick").children) b.setAttribute("aria-pressed", !b.dataset.quick);
      }
    },
    true,
  );
  function params(p) {
    if (state.tab !== "sessions") return;
    if (quick && quick !== "temp") p.set("quick", quick);
    if ($("group").value) p.set("group", $("group").value);
    if ($("path-filter").value) p.set("kind", $("path-filter").value);
  }
  function rows() {
    arrangeAll();
    let last;
    [...$("sessions-body").rows].forEach((row, i) => {
      const label = state.sessions[i]?.group_label;
      if (label && last !== label) {
        const header = document.createElement("tr");
        header.className = "group-row";
        const cell = header.insertCell();
        cell.colSpan = 9;
        cell.textContent = label;
        row.before(header);
        last = label;
      }
    });
    document.querySelectorAll(".agent-card").forEach((card) => {
      const name = card.querySelector(".agent-name").textContent.split(" · ")[0];
      const button = document.createElement("button");
      button.className = "text-action";
      button.textContent = "Обновить";
      button.onclick = (e) => {
        e.stopPropagation();
        startScan(name);
      };
      card.append(button);
      card.tabIndex = 0;
      card.onclick = (e) => {
        $("agent-filter").value = name;
        filterChanged(e);
      };
      card.onkeydown = (e) => {
        if (e.key === "Enter" && e.target === card) card.click();
      };
    });
  }
  $("sessions-body").oncontextmenu = (e) => {
    const row = e.target.closest("[data-session]");
    const item = state.sessions.find((s) => s.id === row?.dataset.session);
    if (!item) return;
    e.preventDefault();
    show(
      `<h3>${esc(item.title)}</h3><div class="tools"><button id="copy-id">Копировать ID</button><button id="copy-path">Пути журналов</button><button id="copy-project">Путь проекта</button><button id="reveal">Открыть папку журнала</button></div>`,
    );
    for (const [id, value] of [
      ["copy-id", item.session_id],
      ["copy-path", item.storage_paths?.join("\n")],
      ["copy-project", item.cwd],
    ]) {
      $(id).disabled = !value;
      $(id).onclick = action(() => copy(value));
    }
    $("reveal").onclick = action(() =>
      api("/api/reveal?scan_id=" + scan() + "&uid=" + encodeURIComponent(item.id), { method: "POST" }),
    );
  };
  let cache, details;
  function getReport() {
    const id = scan();
    if (cache?.id !== id) {
      const record = { id };
      cache = record;
      record.promise = api("/api/recommendations?scan_id=" + id)
        .then((data) => {
          if (cache === record) {
            details = data;
            selection();
          }
          return data;
        })
        .catch((e) => {
          if (cache === record) cache = null;
          throw e;
        });
    }
    return cache.promise;
  }
  function summary(data) {
    const draw = (report) => {
      $("dashboard").innerHTML =
        `<strong>${data.inventory_count ?? data.total} сессий</strong><span>Журналы · ${bytes(data.loaded_bytes)}</span><span>TEMP · ${report ? bytes(report.temporary) : "…"}</span><button class="text-action" id="to-report">К очистке · ${report ? bytes(report.available) : "…"}</button>`;
      $("to-report").onclick = () => document.querySelector('[data-tab="recommendations"]').click();
      if (report)
        document.querySelectorAll(".agent-card").forEach((card) => {
          const agent = card.querySelector(".agent-name").textContent.split(" · ")[0];
          card.querySelector(".agent-root").textContent = "TEMP · " + bytes(report.by_agent[agent]);
        });
    };
    if (state.tab !== "sessions") return;
    draw();
    if (state.canDelete)
      getReport()
        .then((report) => {
          if (state.scan.id === data.scan.id && state.canDelete && report === details) draw(report);
        })
        .catch(() => {
          if ($("to-report") && state.scan.id === data.scan.id)
            $("to-report").textContent = "Повторить проверку";
        });
  }
  function selection() {
    document
      .querySelectorAll("#extra .candidate-check")
      .forEach((box) => (box.checked = state.selectedCandidates.has(box.dataset.id)));
    $("archive").hidden = !state.selectedSessions.size || !state.canDelete;
    $("estimate").textContent = "";
    if (
      !state.canDelete ||
      !details ||
      cache?.id !== state.scan?.id ||
      (!state.selectedCandidates.size && !state.selectedSessions.size)
    )
      return;
    const paths = new Map();
    for (const i of details.items) {
      if (
        !i.blocked &&
        (state.selectedCandidates.has(i.id) ||
          (i.auto &&
            ["", "temporary"].includes($("path-filter").value) &&
            i.owners.some((id) => state.selectedSessions.has(id))))
      )
        paths.set(i.canonical, i.size);
    }
    let size = 0;
    for (const [path, value] of paths) {
      let parent = path;
      while (parent.lastIndexOf("/") > 0) {
        parent = parent.slice(0, parent.lastIndexOf("/"));
        if (paths.has(parent)) break;
      }
      if (parent === path || !paths.has(parent)) size += value;
    }
    if (paths.size) $("estimate").textContent = " · Оценка папок " + bytes(size);
  }
  $("archive").onclick = action(async () => {
    const r = await fetch("/api/export?scan_id=" + scan(), {
      method: "POST",
      headers: { ...auth, "Content-Type": "application/json" },
      body: JSON.stringify([...state.selectedSessions]),
    });
    if (!r.ok) throw Error((await r.json()).detail);
    download("sessions.zip", await r.blob());
  });
  async function recommendations(panel, request) {
    if (!state.canDelete) {
      panel.textContent = "Для проверки папок завершите сканирование.";
      return;
    }
    panel.textContent = "Проверяем содержимое папок…";
    const report = await getReport();
    if (request !== state.request) return;
    const auto = report.items.filter((i) => i.auto);
    const link = (i) =>
      `<button class="text-action" data-session-link="${esc(i.id)}">${esc(i.title)}</button>`;
    panel.innerHTML = `<h2>Проверенные TEMP · ${bytes(report.available)}</h2>
      <p>Выбор по умолчанию включает папки с подтверждением создания или командой создания. Перед удалением проверьте пути.</p>
      <button class="button primary" id="pick" ${auto.length ? "" : "disabled"}>Выбрать проверенные (${auto.length})</button>
      ${[
        ["Готовы к проверке", (i) => i.auto],
        ["Не подтверждено", (i) => !i.auto && !i.blocked && i.kind === "temporary"],
        ["Вне проектов и TEMP", (i) => !i.blocked && i.kind === "external"],
        ["В проекте", (i) => !i.blocked && i.kind === "project"],
        ["Защищены", (i) => i.blocked],
      ]
        .map(([label, test]) => {
          const list = report.items.filter(test);
          return list.length
            ? `<details ${list[0].auto ? "open" : ""}><summary>${label} · ${list.length}</summary>${list.map((i) => `<article><label><input type="checkbox" class="candidate-check" data-id="${esc(i.id)}" ${i.blocked ? "disabled" : ""}> ${esc(i.path)} · ${bytes(i.size)}</label><small>${esc(i.reason)} · ${link({ title: "Открыть сессию", id: i.session })}</small></article>`).join("")}</details>`
            : "";
        })
        .join("")}
      <h3>Крупнейшие журналы</h3>${report.largest.map((i) => `<div>${bytes(i.size)} · ${link(i)}</div>`).join("")}
      <div class="tools"><button class="text-action" id="older-logs">Проверить сессии старше 30 дней</button><button class="text-action" id="duplicates">Сравнить журналы по содержимому</button></div><div id="matches"></div>`;
    panel.onclick = (e) => {
      if (e.target.dataset.sessionLink) openDetails(e.target.dataset.sessionLink);
    };
    $("pick").onclick = () => {
      $("clear-selection").click();
      auto.forEach((i) => state.selectedCandidates.add(i.id));
      panel
        .querySelectorAll(".candidate-check")
        .forEach((c) => (c.checked = state.selectedCandidates.has(c.dataset.id)));
      updateSelection();
    };
    $("older-logs").onclick = () => {
      document.querySelector('[data-tab="sessions"]').click();
      $("quick").firstChild.click();
      $("quick").querySelector('[data-quick="old"]').click();
    };
    $("duplicates").onclick = action(async (e) => {
      e.target.disabled = true;
      const out = $("matches");
      out.textContent = "Сравниваем файлы…";
      try {
        const result = await api("/api/duplicates?scan_id=" + scan());
        out.innerHTML =
          (result.groups
            .map(
              (group) =>
                "<article>" + group.map((i) => link(i) + " · " + esc(i.path)).join("<br>") + "</article>",
            )
            .join("") || "Совпадений нет.") + esc(result.errors.join("\n"));
      } finally {
        e.target.disabled = false;
      }
    });
  }
  function progress(p) {
    cache = details = null;
    $("dashboard").textContent = "";
    $("pause").disabled = $("stop").disabled = !p || p.stage === "saving";
    $("scan-spinner").hidden = !!p?.paused;
    $("pause").textContent = p?.paused ? "Продолжить" : "Пауза";
    $("eta").textContent =
      p?.elapsed != null
        ? `Прошло ${p.elapsed} с${p.resumed ? " · проверено до прерывания " + p.resumed : ""}${p.eta != null ? " · осталось около " + p.eta + " с" : ""}`
        : "";
  }
  for (const id of ["pause", "stop"])
    $(id).onclick = action(() =>
      api(
        "/api/scans/" +
          scan() +
          "/" +
          (id === "stop" ? "cancel" : state.scan.progress?.paused ? "resume" : "pause"),
        { method: "POST" },
      ),
    );
  function settings(panel, config) {
    cache = details = null;
    panel
      .querySelector("h3")
      .insertAdjacentHTML(
        "afterend",
        `<label>Сохранять последние сессии каждого проекта <input type="number" id="keep-last" min="0" max="1000" value="${config.keep_last || 0}"></label>`,
      );
    panel.insertAdjacentHTML(
      "beforeend",
      `<div class="tools"><button class="text-action" id="save-config">Экспорт настроек</button><label>Импорт JSON <input type="file" id="import-config" accept=".json"></label><button class="text-action" id="diagnostics">Проверить CLI</button><button class="text-action" id="updates">Проверить обновления</button></div><pre id="report"></pre>`,
    );
    $("save-config").onclick = () => json("settings", config);
    $("import-config").onchange = action(async (e) => {
      const imported = JSON.parse(await e.target.files[0].text());
      if (!Object.keys(config).every((k) => Object.hasOwn(imported, k)))
        throw Error("Неполный файл настроек");
      if (confirm("Заменить текущие настройки, включая исключения?\n" + JSON.stringify(imported, null, 2))) {
        await api("/api/settings", { method: "PUT", body: JSON.stringify(imported) });
        refresh();
      }
    });
    $("diagnostics").onclick = action(async () => {
      $("report").textContent = (await api("/api/diagnostics"))
        .map(
          (a) =>
            a.name +
            " · " +
            (a.cli || "CLI не найден") +
            " · " +
            a.path +
            (a.found ? "" : " (нет папки)") +
            (a.read_only ? " · только чтение" : ""),
        )
        .join("\n");
    });
    $("updates").onclick = action(async () => {
      const r = await fetch("https://api.github.com/repos/DONXAKer/AgentSessionCleaner/releases/latest", {
        referrerPolicy: "no-referrer",
        credentials: "omit",
      });
      if (!r.ok) throw Error("Нет доступной информации о релизах");
      const data = await r.json();
      const current = document.documentElement.dataset.version;
      const latest = String(data.tag_name).replace(/^v/, "");
      const parts = latest.split(".").map(Number);
      const installed = current.split(".").map(Number);
      const diff = parts.findIndex((v, i) => v !== installed[i]);
      const message = diff >= 0 && parts[diff] > installed[diff] ? "Доступна новая версия" : "Обновлений нет";
      $("report").innerHTML =
        `${message} · установлена ${esc(current)} · <a href="https://github.com/DONXAKer/AgentSessionCleaner/releases/latest" rel="noreferrer" target="_blank">Последний релиз · ${esc(data.tag_name)}</a>`;
    });
  }
  const drawer = window.createJournal({
    state,
    $,
    esc,
    api,
    action,
    json,
    download,
    copy,
    scan,
    openDetails,
  });
  return {
    save,
    invalidate: () => {
      cache = details = null;
    },
    params,
    rows,
    summary,
    selection,
    recommendations,
    drawer,
    progress,
    settings,
    limit: () => (state.tab === "sessions" ? Number($("pagesize").value) : 50),
  };
};
