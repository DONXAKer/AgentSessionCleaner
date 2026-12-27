window.showLibrary = async function ({ api, esc, formatBytes, toast, current }) {
  const panel = document.getElementById("extra");
  const dialog = document.getElementById("library-dialog");
  const source = (key) =>
    ({
      shared: "Общие",
      codex: "Codex",
      claude: "Claude",
      kimi: "Kimi",
      qwen: "Qwen",
      gemini: "Gemini",
      copilot: "Copilot",
      cursor: "Cursor",
      opencode: "OpenCode",
    })[key] || key;
  const kind = (item) => (item.kind === "skill" ? "Навык" : "Агент");
  const status = (item) => (item.protected ? "Только чтение" : item.disabled ? "Отключён" : "Установлен");
  const model = (item) => item.model || (item.kind === "skill" ? "Модель сессии" : "Наследуется");
  const actions = { disable: "Отключить", enable: "Включить", trash: "В корзину" };
  const done = { disable: "Отключено", enable: "Включено", trash: "Перемещено в корзину" };
  panel.innerHTML = `<section class="library">
    <div class="library-tools">
      <input type="search" aria-label="Поиск по библиотеке" placeholder="Название, описание или модель">
      <select aria-label="Тип"><option value="">Все типы</option><option value="skill">Навыки</option><option value="agent">Агенты</option></select>
      <select aria-label="Источник"><option value="">Все источники</option></select>
      <select aria-label="Состояние определения"><option value="">Все состояния</option><option>Установлен</option><option>Отключён</option><option>Только чтение</option></select>
      <button class="button ghost">Обновить</button>
    </div>
    <div class="tools"><label><input id="conflicts" type="checkbox"> Совпадения и конфликты</label>
      <button class="text-action" id="compare">Сравнить два</button>
      <button class="text-action" id="disable-selection">Отключить выбранные</button>
      <button class="text-action" id="enable-selection">Включить выбранные</button></div>
    <div class="library-count" role="status"></div>
    <div class="library-warnings"></div>
    <div class="library-list"></div>
  </section>`;
  const [query, type, provider, mode, refresh] = panel.querySelector(".library-tools").children;
  const count = panel.querySelector(".library-count");
  const list = panel.querySelector(".library-list");
  let items = [];
  const conflicts = panel.querySelector("#conflicts");
  conflicts.onchange = render;
  const selected = () => Array.from(list.querySelectorAll("input:checked"), (b) => b.value);
  const details = async (keys) => Promise.all(keys.map((id) => api("/api/library/" + id)));
  panel.querySelector("#compare").onclick = async () => {
    if (selected().length !== 2) return toast("Выберите две инструкции");
    try {
      const data = await details(selected());
      if (!current()) return;
      dialog.innerHTML =
        '<div class="modal-header"><h2 id="library-title">Сравнение инструкций</h2><button class="icon-button">×</button></div><div class="library-body comparison">' +
        data
          .map(
            (item) =>
              `<div><b>${esc(item.name)} · ${esc(model(item))}</b><p>${esc(item.file)}</p><pre>${esc(item.text)}</pre></div>`,
          )
          .join("") +
        "</div>";
      dialog.querySelector("button").onclick = () => dialog.close();
      dialog.showModal();
    } catch (error) {
      toast(error.message);
    }
  };
  for (const action of ["enable", "disable"])
    panel.querySelector("#" + action + "-selection").onclick = async () => {
      try {
        const data = (await details(selected())).filter(
          (i) => !i.protected && i.disabled === (action === "enable"),
        );
        if (!data.length) return toast("Нет подходящих инструкций");
        if (
          !current() ||
          !confirm(
            actions[action] +
              " выбранные инструкции? Общие навыки изменятся для всех CLI.\n" +
              data.map((i) => i.path).join("\n"),
          )
        )
          return;
        const errors = [];
        for (const item of data) {
          try {
            await api("/api/library/" + item.id, {
              method: "POST",
              body: JSON.stringify({ action, revision: item.revision, confirm: true }),
            });
          } catch (e) {
            errors.push(item.name + " · " + e.message);
          }
        }
        if (current()) await load();
        toast(errors.join("\n") || done[action] + " · " + data.length);
      } catch (error) {
        toast(error.message);
      }
    };
  let detailRequest = 0;

  function render() {
    const term = query.value.trim().toLocaleLowerCase();
    const rows = items.filter(
      (item) =>
        (!conflicts.checked || item.match) &&
        (!type.value || item.kind === type.value) &&
        (!provider.value || item.source === provider.value) &&
        (!mode.value || status(item) === mode.value) &&
        [item.name, item.description, item.model, item.version, item.protected]
          .join(" ")
          .toLocaleLowerCase()
          .includes(term),
    );
    count.textContent = `Показано ${rows.length} из ${items.length}. Откройте название, чтобы прочитать инструкцию.`;
    list.innerHTML = rows.length
      ? rows
          .map(
            (item) => `
      <div class="definition-row"><input type="checkbox" value="${esc(item.id)}" aria-label="Выбрать ${esc(item.name)}"><button class="definition" data-key="${esc(item.id)}">
        <span><strong>${esc(item.name)}</strong> ${esc(item.match)}<small>${esc(item.description || "Без описания")}</small></span>
        <span>${kind(item)}<small>${esc(source(item.source))}</small></span>
        <span>${esc(model(item))}<small>${item.inherited && item.model ? "По умолчанию" : esc(item.effort)}</small></span>
        <span class="definition-state ${item.disabled ? "off" : ""}">${status(item)}</span>
      </button></div>`,
          )
          .join("")
      : '<div class="empty-state">Совпадений нет.</div>';
  }

  async function load() {
    refresh.disabled = true;
    list.replaceChildren();
    count.textContent = "Читаем определения…";
    try {
      const data = await api("/api/library");
      if (!current()) return;
      items = data.items;
      const names = new Map(),
        texts = new Map();
      for (const i of items) {
        i.key = i.kind + " " + i.name.toLowerCase();
        names.set(i.key, (names.get(i.key) || 0) + 1);
        texts.set(i.digest, (texts.get(i.digest) || 0) + 1);
      }
      for (const i of items)
        i.match =
          i.digest && texts.get(i.digest) > 1
            ? "· одинаковый текст"
            : names.get(i.key) > 1
              ? "· совпадает имя"
              : "";
      const previous = provider.value;
      provider.options.length = 1;
      for (const key of new Set(items.map((item) => item.source))) provider.add(new Option(source(key), key));
      provider.value = previous;
      panel.querySelector(".library-warnings").textContent = data.warnings.join("\n");
      render();
    } catch (error) {
      count.textContent = error.message;
    } finally {
      refresh.disabled = false;
    }
  }

  async function open(key) {
    const request = ++detailRequest;
    let item;
    try {
      item = await api("/api/library/" + key);
    } catch (error) {
      toast(error.message);
      return;
    }
    if (!current() || request !== detailRequest) return;
    dialog.innerHTML = `<div class="modal-header">
      <div><p class="eyebrow">${kind(item)} · ${esc(source(item.source))} · ${status(item)}</p>
      <h2 id="library-title">${esc(item.name)}</h2></div>
      <button class="icon-button" aria-label="Закрыть">×</button></div>
      <div class="library-body">
        <p>${esc(item.description || "Без описания")}</p>
        <dl class="metadata-grid">
          <dt>Модель</dt><dd>${esc(model(item))} ${item.inherited && item.model ? "(из настроек CLI)" : ""}</dd>
          ${item.effort ? `<dt>Рассуждение</dt><dd>${esc(item.effort)}</dd>` : ""}
          ${item.version ? `<dt>Версия</dt><dd>${esc(item.version)}</dd>` : ""}
          <dt>Файл</dt><dd>${esc(item.file)}</dd>
        </dl>
        <h3>Инструкция</h3><pre>${esc(item.text || "Нет текста инструкции")}</pre>
      </div>
      <div class="library-actions">${
        item.protected
          ? esc(item.protected)
          : `
        <button class="button ghost" id="edit-instruction">Изменить текст</button>
        <button class="button ghost" data-action="${item.disabled ? "enable" : "disable"}">${item.disabled ? "Включить" : "Отключить"}</button>
        <button class="button danger" data-action="trash">В корзину…</button>`
      }</div>`;
    dialog.querySelector(".icon-button").onclick = () => dialog.close();
    const edit = dialog.querySelector("#edit-instruction");
    if (edit)
      edit.onclick = () => {
        const input = document.createElement("textarea");
        input.rows = 16;
        input.value = item.text;
        input.style.width = "100%";
        dialog.querySelector("pre").replaceWith(input);
        edit.textContent = "Сохранить с резервной копией";
        edit.onclick = async () => {
          edit.disabled = true;
          try {
            const result = await api("/api/library/" + key, {
              method: "PUT",
              body: JSON.stringify({ revision: item.revision, text: input.value }),
            });
            dialog.close();
            toast("Копия · " + result.backup);
            if (current()) await load();
          } catch (error) {
            edit.disabled = false;
            alert(error.message);
          }
        };
      };
    for (const button of dialog.querySelectorAll("[data-action]")) {
      button.onclick = async () => {
        const action = button.dataset.action;
        const target = action === "trash" ? "В системную корзину" : "Новое расположение\n" + item.destination;
        const shared =
          item.source === "shared" ? "Изменение затронет все CLI, использующие общий навык.\n" : "";
        const scope = item.kind === "skill" ? "Вся папка навыка со всеми файлами" : "Файл агента";
        if (
          !confirm(
            `${actions[action]}?\n${shared}${scope} · ${formatBytes(item.size)}\n${item.path}\n\n${target}`,
          )
        )
          return;
        dialog.querySelectorAll("[data-action]").forEach((b) => (b.disabled = true));
        try {
          await api("/api/library/" + key, {
            method: "POST",
            body: JSON.stringify({ action, revision: item.revision, confirm: true }),
          });
          toast(done[action]);
        } catch (error) {
          toast(error.message);
        }
        if (request === detailRequest && current()) {
          dialog.close();
          await load();
        }
      };
    }
    dialog.showModal();
    dialog.querySelector(".library-body").scrollTop = 0;
  }
  refresh.onclick = load;
  for (const control of [query, type, provider, mode]) control.oninput = render;
  list.onclick = (e) => {
    const button = e.target.closest("[data-key]");
    if (button) open(button.dataset.key);
  };
  await load();
};
