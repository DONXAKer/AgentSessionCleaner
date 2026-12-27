(() => {
  const $ = id => document.getElementById(id);
  const names = {
    temporary: "Временные папки", project: "Папки проекта",
    external: "Вне проекта и TEMP", session: "Журналы и хранилища сессий", blocked: "Защищённые объекты"
  };
  let version = 0;
  window.chooseCleanup = async ({api, esc, formatBytes, selection, preview, kind}) => {
    const current = ++version;
    const dialog = $("options-dialog"), content = $("options-content"), review = $("review-options");
    $("cancel-options").onclick = () => dialog.close();
    content.textContent = "Проверяем пути и доступность файлов…";
    $("options-total").textContent = "";
    review.disabled = true;
    dialog.showModal();
    let items;
    try {
      ({items} = await api("/api/deletions/options", {method:"POST", body:JSON.stringify(selection)}));
    } catch (error) {
      if (current === version) content.textContent = error.message;
      return;
    }
    if (!dialog.open || current !== version) return;
    if(kind){
      items=items.filter(i=>selection.candidate_ids.includes(i.id) ||
        (kind==="not-temporary"?["project","external"].includes(i.kind):i.kind===kind));
      selection.temporary_only=kind==="temporary";
    }
    const groups = {};
    items.forEach((item, index) => {
      item.index = index;
      const key = item.blocked ? "blocked" : item.kind;
      (groups[key] ||= []).push(item);
    });
    function bytes(rows) {
      const ids = new Set(rows.map(i => i.id));
      return rows.reduce((sum, i) => sum + (i.ancestors?.some(id => ids.has(id)) ? 0 : i.size), 0);
    }
    content.innerHTML = '<p>Проверьте пути. Для папок вне проекта и TEMP потребуется отдельное подтверждение.</p>' +
      Object.entries(names).map(([key, title]) => {
        const rows = groups[key];
        if (!rows) return "";
        const bulk = key !== "blocked" && key !== "external";
        return `<section class="option-group">
          ${bulk ? `<input type="checkbox" data-group="${key}" aria-label="${title}">` : "<span></span>"}
          <details><summary>${title} · ${rows.length} <strong>${formatBytes(bytes(rows))}</strong></summary>
          ${rows.map(i => `<label class="option-path">
            <input type="checkbox" data-option="${i.index}" ${i.blocked ? "disabled" : ""}>
            <span>${i.title ? esc(i.title) + "<br>" : ""}${i.paths.map(esc).join("<br>")}
            ${i.confidence === "inferred" ? "<small>Создание не подтверждено</small>" : ""}
            ${i.blocked ? `<small class="preview-blocked">${esc(i.blocked)}</small>` : ""}</span>
            <span>${formatBytes(i.size)}</span></label>`).join("")}</details></section>`;
      }).join("") || "Доступных объектов нет";
    const sync = () => {
      const chosen = items.filter(i => i.checked);
      const parents = new Set(chosen.map(i => i.id));
      const conflict = items.some(i => !i.checked && i.ancestors?.some(id => parents.has(id)));
      content.querySelectorAll("[data-option]").forEach(box => box.checked = items[box.dataset.option].checked);
      content.querySelectorAll("[data-group]").forEach(box => {
        const rows = groups[box.dataset.group];
        box.checked = rows.every(i => i.checked);
        box.indeterminate = !box.checked && rows.some(i => i.checked);
      });
      $("options-total").textContent = conflict ? "Снимите выбор с родительской папки или проверьте вложенные пути."
        : `Выбрано ${chosen.length} · около ${formatBytes(bytes(chosen))}`;
      review.disabled = !chosen.length || conflict;
    };
    content.onchange = e => {
      const {group, option} = e.target.dataset;
      if (group) {
        groups[group].forEach(i => i.checked = e.target.checked);
      } else if (option !== undefined) {
        const item = items[option];
        item.checked = e.target.checked && (item.kind !== "external" ||
          window.confirm(`Папка находится вне проектов и TEMP. Включить её в очистку со всем содержимым?\n\n${item.paths[0]}\n${formatBytes(item.size)}`));
      }
      sync();
    };
    review.onclick = () => {
      const chosen = items.filter(i => i.checked && !i.blocked);
      const ids = test => chosen.filter(test).map(i => i.id);
      dialog.close();
      preview({...selection, session_ids:ids(i => i.kind === "session"),
        candidate_ids:ids(i => i.kind !== "session"), confirmed_external_ids:ids(i => i.kind === "external")});
    };
    sync();
  };
})();
