window.createJournal = ({ state, $, esc, api, action, json, download, copy, scan, openDetails }) => {
  const labels = {
    overview: "Обзор",
    dialog: "Диалог",
    commands: "Команды и результаты",
    files: "Файлы",
    folders: "Папки",
    errors: "Ошибки",
  };
  let focus;
  return (s, kind, loading) => {
    const root = $("drawer-content");
    const id = scan() + "&uid=" + encodeURIComponent(s.id);
    if (focus?.id !== id || loading) focus = { id, tab: kind ? "folders" : "overview", query: "" };
    if (focus.analysis !== s.analysis) {
      focus.data = null;
      focus.analysis = s.analysis;
    }
    const view = focus;
    const original = document.createElement("section");
    original.append(...root.childNodes);
    const tabs = document.createElement("div");
    tabs.className = "tools journal-tabs";
    tabs.innerHTML = Object.entries(labels)
      .map(([v, title]) => `<button class="text-action" data-view="${v}">${title}</button>`)
      .join("");
    const output = document.createElement("section");
    root.replaceChildren(tabs, original, output);
    const load = () =>
      (view.data ??= api("/api/journal?scan_id=" + id).catch((e) => {
        view.data = null;
        throw e;
      }));
    const render = async () => {
      const tab = view.tab;
      for (const b of tabs.children) b.setAttribute("aria-pressed", b.dataset.view === tab);
      original.hidden = !["overview", "folders"].includes(tab);
      original.querySelector("dl").hidden = tab === "folders";
      output.hidden = !original.hidden;
      if (output.hidden) return;
      output.textContent = "Читаем журнал…";
      try {
        const data = await load();
        if (tab !== view.tab || !output.isConnected) return;
        output.innerHTML = `<p>${Object.entries(data.metadata)
          .map(([k, v]) => esc(k) + " · " + esc(v))
          .join(" / ")}</p>
          <div class="tools"><input type="search" placeholder="Поиск по вкладке"><button class="text-action" data-md>Markdown</button><button class="text-action" data-json>JSON</button>
          ${data.resume ? '<button class="text-action" data-resume>Копировать команду продолжения</button>' : ""}</div><div class="entries"></div>`;
        const input = output.querySelector("input"),
          list = output.lastElementChild;
        input.value = view.query;
        input.oninput = () => {
          view.query = input.value;
          const matches = data[tab].filter((text) => text.toLowerCase().includes(view.query.toLowerCase()));
          list.textContent = matches.length ? "" : "Нет записей";
          let start = 0;
          const more = document.createElement("button");
          more.textContent = "Показать ещё";
          more.onclick = () => {
            more.remove();
            for (const text of matches.slice(start, start + 100)) {
              const pre = document.createElement("pre");
              pre.textContent = text;
              list.append(pre);
            }
            start += 100;
            if (start < matches.length) list.append(more);
          };
          more.onclick();
        };
        input.oninput();
        output.querySelector("[data-json]").onclick = () => json("session", { session: s, ...data });
        output.querySelector("[data-md]").onclick = () =>
          download(
            "session.md",
            new Blob(
              [
                "# " +
                  s.title +
                  "\n\n" +
                  ["dialog", "commands", "files", "errors"]
                    .map((k) => "## " + labels[k] + "\n\n" + data[k].join("\n\n"))
                    .join("\n\n"),
              ],
              { type: "text/markdown" },
            ),
          );
        if (data.resume) output.querySelector("[data-resume]").onclick = action(() => copy(data.resume));
      } catch (e) {
        if (tab === view.tab) output.textContent = e.message;
      }
    };
    tabs.onclick = (e) => {
      if (e.target.dataset.view) {
        view.tab = e.target.dataset.view;
        render();
      }
    };
    original
      .querySelector(".section-heading")
      .insertAdjacentHTML("afterend", '<div class="tools categories"></div>');
    const categories = original.querySelector(".categories");
    for (const [key, label] of Object.entries({
      "": "По фильтру",
      temporary: "TEMP",
      project: "Проект",
      external: "Внешние",
    })) {
      const button = document.createElement("button");
      button.textContent = label;
      button.className = "text-action";
      button.setAttribute("aria-pressed", key === (kind || ""));
      button.onclick = () => openDetails(s.id, key || null);
      categories.append(button);
    }
    render();
  };
};
