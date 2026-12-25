(() => {
  const $ = (id) => document.getElementById(id);

  async function requestJSON(method, url, body) {
    const opts = body !== undefined
      ? { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : { method };
    try {
      const resp = await fetch(url, opts);
      const data = await resp.json().catch(() => ({ ok: false, error: "请求失败，请稍后重试" }));
      return { ok: resp.ok && data.ok !== false, status: resp.status, data };
    } catch (_) {
      return { ok: false, status: 0, data: { ok: false, error: "网络连接失败，请稍后重试" } };
    }
  }
  const postJSON = (url, body = {}) => requestJSON("POST", url, body);

  function notify(title, category = "info", dialog = document.querySelector("dialog[open]")) {
    const feedback = dialog?.open && dialog.querySelector(".hb-dialog-feedback");
    if (feedback) {
      feedback.classList.toggle("hb-danger", category === "error");
      feedback.textContent = title;
      return;
    }
    const t = $("toaster");
    if (t?.toast) t.toast({ category, title, duration: category === "error" ? 4000 : 2400 });
  }

  function makeEl(tag, className = "", text = "") {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (text) n.textContent = text;
    return n;
  }

  async function withBusy(btn, busyText, fn) {
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = busyText;
    try { return await fn(); } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

  function confirmDelete(title) {
    const dlg = $("hb-confirm-dialog");
    $("hb-confirm-message").textContent = `将删除「${title}」及其已收录的文章，此操作无法撤销。`;
    return new Promise(resolve => {
      dlg.addEventListener("close", () => {
        const confirmed = dlg.returnValue === "delete";
        dlg.returnValue = "";
        resolve(confirmed);
      }, { once: true });
      dlg.showModal();
    });
  }

  const readSelectValue = (el, ev) => ev?.detail?.value ?? el.querySelector("input[type='hidden']")?.value ?? "";

  function initDialogs() {
    document.addEventListener("click", (e) => {
      if (!(e.target instanceof Element)) return;
      const open = e.target.closest("[data-open-dialog]");
      if (open) {
        const d = $(open.dataset.openDialog);
        if (d?.showModal && !d.open) {
          d.showModal();
          d.querySelector("input:not([type='hidden']):not([type='file']), textarea")?.focus();
        }
        return;
      }
      const close = e.target.closest("[data-close-dialog]");
      if (close) { const d = $(close.dataset.closeDialog); if (d?.open) d.close(); return; }
      if (e.target instanceof HTMLDialogElement && e.target.open && e.target.id !== "hb-confirm-dialog") e.target.close();
    });
    for (const feedback of document.querySelectorAll(".hb-dialog-feedback")) {
      feedback.closest("dialog").addEventListener("close", () => { feedback.textContent = ""; });
    }
    $("hb-add-feed-dialog")?.addEventListener("close", () => {
      $("add-feed-form")?.reset();
      const box = $("feed-discover-results");
      if (box) { box.innerHTML = ""; box.hidden = true; }
    });
  }

  let pollingEdition = false;

  async function pollUntilDone(intervalMs, check) {
    while (true) {
      await new Promise(resolve => setTimeout(resolve, intervalMs));
      if (!document.hidden && await check()) return;
    }
  }

  function setRefreshBtn(btn, busy) {
    if (!btn) return;
    btn.disabled = busy;
    btn.dataset.busy = busy ? "true" : "false";
    const text = busy ? "更新中…" : (btn.dataset.idleLabel || "更新日报");
    const lbl = btn.querySelector(".hb-btn-label");
    lbl ? (lbl.textContent = text) : (btn.textContent = text);
  }

  function setEditionBusy(head, btn, stageEl, busy, stageText = "") {
    if (head) head.dataset.busy = busy ? "true" : "false";
    setRefreshBtn(btn, busy);
    if (stageEl) {
      stageEl.hidden = !busy;
      if (busy) stageEl.textContent = stageText || "刷新订阅中";
    }
  }

  function pollEdition(head, btn, stageEl) {
    if (pollingEdition) return;
    pollingEdition = true;
    pollUntilDone(1000, async () => {
      const res = await requestJSON("GET", "/api/status");
      if (!res.ok) return;
      const st = res.data;
      if (st.state !== "idle") {
        setEditionBusy(head, btn, stageEl, true, st.stage);
        return;
      }
      pollingEdition = false;
      if (st.last_error && st.last_result === "edition_error") {
        setEditionBusy(head, btn, stageEl, false);
        notify(st.last_error, "error");
        postJSON("/api/status/dismiss").catch(() => {});
      } else if (st.last_result === "empty" || st.last_result === "no_signal") {
        setEditionBusy(head, btn, stageEl, false);
        notify(st.last_result === "empty" ? "近 24 小时暂无新内容" : "本次没有需要报道的新内容", "info");
      } else if (st.last_result === "ready") {
        const target = st.latest_edition_id ? `/editions/${st.latest_edition_id}` : "/";
        window.location.href = target;
      } else {
        setEditionBusy(head, btn, stageEl, false);
        if (st.last_result === "sync_error") notify(st.last_error || "刷新失败", "error");
      }
      return true;
    });
  }

  function showTranslation(btn, data) {
    const box = document.createElement("div");
    box.className = "typeset";
    box.innerHTML = data.safe_translation_html;
    btn.replaceWith(box);
    const zhTitle = data.zh_title;
    if (!zhTitle || document.querySelector(".hb-source-list") || $("entry-panel-summary")) return;
    const h1 = $("entry-page-title");
    const sub = $("entry-page-subtitle");
    if (h1 && h1.textContent.trim() !== zhTitle) h1.textContent = zhTitle;
    if (sub) sub.hidden = sub.textContent.trim() === zhTitle;
  }

  function watchTranslation(btn) {
    pollUntilDone(1500, async () => {
      const res = await requestJSON("GET", `/api/entries/${btn.dataset.entryId}/translation`);
      if (res.ok && res.data.translating && !res.data.ready) return;
      if (res.ok && res.data.ready) showTranslation(btn, res.data);
      else {
        btn.disabled = false;
        btn.textContent = "生成译文";
      }
      return true;
    });
  }

  function canReloadFeeds() {
    return !document.querySelector("dialog[open], #btn-import-opml:disabled");
  }

  function initActions() {
    document.addEventListener("click", async (e) => {
      if (!(e.target instanceof Element)) return;
      if (e.target.closest("[data-action='nav-back']")) {
        try {
          if (document.referrer && new URL(document.referrer).origin === location.origin && history.length > 1) {
            e.preventDefault();
            history.back();
          }
        } catch (_) {}
        return;
      }

      const genBtn = e.target.closest("[data-action='generate-edition']");
      if (genBtn) {
        const head = $("hb-edition-head");
        const stageEl = $("hb-progress-stage");
        setEditionBusy(head, genBtn, stageEl, true);
        const res = await postJSON("/api/editions/generate", { sync_first: true });
        if (res.ok || (res.status === 409 && res.data.job === "edition")) pollEdition(head, genBtn, stageEl);
        else { setEditionBusy(head, genBtn, stageEl, false); notify(res.data.error || "更新失败", "error"); }
        return;
      }

      const ftBtn = e.target.closest("[data-action='fetch-fulltext']");
      if (ftBtn) {
        const eid = ftBtn.dataset.entryId;
        const res = await withBusy(ftBtn, "获取中…", () => postJSON(`/api/entries/${eid}/fetch-fulltext`, {}));
        if (res.ok && res.data.updated) {
          const tab = document.querySelector("#entry-view-tabs [aria-selected=true]");
          history.replaceState({ refreshedTab: tab?.id || "entry-tab-original", scrollY }, "");
          location.reload();
        } else notify(res.data.error || "未能获取全文", "error");
        return;
      }

      const transBtn = e.target.closest("[data-action='translate-full']");
      if (transBtn) {
        const eid = transBtn.dataset.entryId;
        const res = await withBusy(transBtn, "翻译中…", () => postJSON(`/api/entries/${eid}/translate`, {}));
        if (res.ok && res.data.safe_translation_html) showTranslation(transBtn, res.data);
        else notify(res.data.error || "未能生成译文，请稍后重试", "error");
        return;
      }

      const syncBtn = e.target.closest("[data-action='sync-feed']");
      if (syncBtn) {
        const res = await withBusy(syncBtn, "刷新中…", () => postJSON(`/api/feeds/${syncBtn.dataset.feedId}/sync`, {}));
        if (res.ok) {
          if (res.data.feeds_failed) notify("刷新异常", "error");
          else if (res.data.inserted > 0) notify(`已刷新，新增 ${res.data.inserted} 篇文章`, "success");
          else notify(res.data.seeded_skipped > 0 ? "近 24 小时无新文章" : "已是最新", "info");
          if (res.data.inserted || res.data.feeds_failed || syncBtn.closest("tr").querySelector(".hb-feed-error")) {
            setTimeout(() => {
              if (canReloadFeeds()) location.reload();
            }, 900);
          }
        } else notify(res.data.error || "刷新失败", "error");
        return;
      }

      const editBtn = e.target.closest("[data-action='edit-feed']");
      if (editBtn) {
        const dlg = $("hb-edit-feed-dialog");
        if (!dlg) return;
        $("feed-edit-id").value = editBtn.dataset.feedId || "";
        $("feed-edit-title").value = editBtn.dataset.feedTitle || "";
        $("feed-edit-url").value = editBtn.dataset.feedUrl || "";
        $("feed-edit-site-url").value = editBtn.dataset.feedSiteUrl || "";
        if (!dlg.open) dlg.showModal();
        $("feed-edit-title")?.focus();
        return;
      }

      const delBtn = e.target.closest("[data-action='delete-feed']");
      if (delBtn) {
        if (!await confirmDelete(delBtn.dataset.feedTitle)) return;
        delBtn.disabled = true;
        const res = await requestJSON("DELETE", `/api/feeds/${delBtn.dataset.feedId}`);
        if (res.ok) location.reload();
        else { delBtn.disabled = false; notify(res.data.error || "删除失败", "error"); }
        return;
      }
    });

    document.addEventListener("change", async (e) => {
      const ed = e.target.closest(".select[data-action='switch-edition']");
      if (ed) { const id = readSelectValue(ed, e); if (id) location.href = `/editions/${encodeURIComponent(id)}`; return; }
      const toggle = e.target.closest(".hb-feed-switch input");
      if (!toggle) return;
      const checked = toggle.checked;
      toggle.disabled = true;
      const res = await requestJSON("PATCH", `/api/feeds/${toggle.dataset.feedId}`, { [toggle.name]: checked });
      toggle.disabled = false;
      if (!res.ok) {
        toggle.checked = !checked;
        notify(res.data.error || "更新失败", "error");
      } else if (toggle.name === "enabled") {
        toggle.closest("tr").dataset.enabled = String(checked);
        const count = document.querySelectorAll("tr[data-enabled=false]").length;
        $("hb-paused").textContent = `已暂停 ${count} 个`;
        $("hb-paused").hidden = !count;
      }
    });
  }

  function initDigestReading() {
    const progress = document.querySelector(".hb-reading-progress");
    if (!progress) return;
    const fallback = !CSS.supports("animation-timeline: scroll(root)");
    const toc = $("hb-digest-toc");
    if (!toc && !fallback) return;

    const desktop = matchMedia("(min-width: 1280px)");
    const links = Array.from(toc?.querySelectorAll("a") || []);
    const items = links.map(link => $(link.hash.slice(1)));
    const rail = toc?.parentElement;
    let current = null;

    function revealCurrent() {
      if (!current || !desktop.matches || !toc.open) return;
      const link = current.getBoundingClientRect();
      const bounds = rail.getBoundingClientRect();
      if (link.top < bounds.top) rail.scrollTop += link.top - bounds.top;
      if (link.bottom > bounds.bottom) rail.scrollTop += link.bottom - bounds.bottom;
    }

    function renderGroup(button) {
      const expanded = button.getAttribute("aria-expanded") === "true";
      const extras = $(button.getAttribute("aria-controls")).querySelectorAll(".hb-toc-extra");
      let hiddenCount = 0;
      for (const row of extras) {
        row.hidden = !expanded && !row.contains(current);
        if (row.hidden) hiddenCount += 1;
      }
      button.hidden = !expanded && hiddenCount === 0;
      button.textContent = expanded ? "收起" : `展开其余 ${hiddenCount} 篇`;
    }

    const toggles = toc?.querySelectorAll(".hb-toc-toggle") || [];
    if (toc) {
      const sync = () => { toc.open = desktop.matches; };
      sync();
      desktop.addEventListener("change", sync);
      toc.addEventListener("toggle", revealCurrent);
      toc.addEventListener("click", (e) => {
        if (desktop.matches || !(e.target instanceof Element)) return;
        const link = e.target.closest("a[href^='#']");
        if (!link) return;
        const target = $(link.hash.slice(1));
        if (!target) return;
        e.preventDefault();
        toc.open = false;
        target.scrollIntoView();
        history.replaceState(null, "", link.hash);
      });
      for (const button of toggles) {
        button.addEventListener("click", () => {
          button.setAttribute("aria-expanded", String(button.getAttribute("aria-expanded") !== "true"));
          renderGroup(button);
        });
      }
    }

    function update() {
      const root = document.documentElement;
      const range = root.scrollHeight - root.clientHeight;
      if (fallback) {
        const fraction = range > 0 ? Math.min(1, Math.max(0, scrollY / range)) : 0;
        progress.style.transform = `scaleX(${fraction})`;
      }
      if (!items.length) return;
      const offset = parseFloat(getComputedStyle(items[0]).scrollMarginTop) + 1;
      let first = 0;
      let end = items.length;
      while (first < end) {
        const mid = Math.floor((first + end) / 2);
        if (items[mid].getBoundingClientRect().top <= offset) first = mid + 1;
        else end = mid;
      }
      const atEnd = range > 0 && scrollY >= range - 1;
      const next = atEnd ? links.at(-1) : links[Math.max(0, first - 1)];
      if (current === next) return;
      current?.removeAttribute("aria-current");
      current = next;
      current.setAttribute("aria-current", "location");
      toggles.forEach(renderGroup);
      revealCurrent();
    }

    window.addEventListener("scroll", update, { passive: true });
    window.addEventListener("resize", () => {
      update();
      revealCurrent();
    });
    new ResizeObserver(update).observe(document.body);
    update();
  }

  function initFeedsPage() {
    const form = $("add-feed-form");
    if (!form) return;
    const discoverBox = $("feed-discover-results");
    const renderCandidates = (cands) => {
      if (!discoverBox) return;
      discoverBox.innerHTML = "";
      discoverBox.hidden = !cands?.length;
      (cands || []).forEach((c) => {
        const b = makeEl("button", "btn", `${c.title || c.url} (${c.feed_type})`);
        b.type = "button";
        b.setAttribute("data-variant", "outline");
        b.setAttribute("data-size", "sm");
        b.onclick = () => { $("feed-add-url").value = c.url; discoverBox.hidden = true; };
        discoverBox.appendChild(b);
      });
    };
    const urlVal = () => $("feed-add-url").value.trim();

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!urlVal()) return notify("请输入链接", "error");
      const addBtn = document.querySelector("button[form='add-feed-form']");
      if (addBtn?.disabled) return;
      const doAdd = () => postJSON("/api/feeds", { url: urlVal(), auto_discover: true });
      const res = addBtn ? await withBusy(addBtn, "添加中…", doAdd) : await doAdd();
      if (res.ok) { location.reload(); return; }
      if (res.data.needs_selection) renderCandidates(res.data.candidates);
      else notify(res.data.error || "添加失败", "error");
    });

    $("edit-feed-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("feed-edit-id").value.trim();
      const feedUrl = $("feed-edit-url").value.trim();
      if (!id || !feedUrl) return notify("请输入订阅链接", "error");
      const saveBtn = document.querySelector("button[form='edit-feed-form']");
      const doSave = () => requestJSON("PATCH", `/api/feeds/${encodeURIComponent(id)}`, {
        title: $("feed-edit-title").value.trim(),
        feed_url: feedUrl,
        site_url: $("feed-edit-site-url").value.trim(),
      });
      const res = saveBtn ? await withBusy(saveBtn, "保存中…", doSave) : await doSave();
      if (res.ok) location.reload();
      else notify(res.data.error || "保存失败", "error");
    });

    $("btn-discover-feed")?.addEventListener("click", async (e) => {
      if (!urlVal()) return notify("请输入链接", "error");
      const btn = e.currentTarget;
      const res = await withBusy(btn, "查找中…", () => postJSON("/api/feeds/discover", { url: urlVal() }));
      if (res.ok && res.data.candidates.length) renderCandidates(res.data.candidates);
      else notify(res.ok ? "未找到可用的订阅源" : res.data.error || "查找失败", "error");
    });

    const syncAllBtn = $("btn-sync-all-feeds");
    const pollSyncAll = () => pollUntilDone(1200, async () => {
      const st = await requestJSON("GET", "/api/status");
      if (!st.ok || st.data.state !== "idle" || !canReloadFeeds()) return;
      location.reload();
      return true;
    });
    if (syncAllBtn?.dataset.busy === "true") pollSyncAll();

    syncAllBtn?.addEventListener("click", async () => {
      const label = syncAllBtn.querySelector(".hb-btn-label");
      syncAllBtn.disabled = true;
      syncAllBtn.dataset.busy = "true";
      if (label) label.textContent = "刷新中…";
      const res = await postJSON("/api/sync?force=true", {});
      if (!res.ok && res.status !== 409) {
        syncAllBtn.disabled = false;
        syncAllBtn.dataset.busy = "false";
        if (label) label.textContent = "刷新全部";
        notify(res.data.error || "刷新失败", "error");
        return;
      }
      pollSyncAll();
    });

    const dialog = $("hb-opml-dialog");
    const dropzone = $("hb-opml-dropzone");
    const fileInput = $("opml-file-input");
    const fileLabel = $("hb-opml-file-label");
    const placeholder = fileLabel.textContent;
    const xmlInput = $("opml-xml-input");
    dialog.addEventListener("close", () => {
      xmlInput.value = "";
      fileInput.value = "";
      fileLabel.textContent = placeholder;
    });
    fileInput.addEventListener("change", () => {
      fileLabel.textContent = fileInput.files[0]?.name || placeholder;
    });
    for (const event of ["dragenter", "dragover", "dragleave", "drop"]) {
      dropzone.addEventListener(event, (e) => {
        e.preventDefault();
        dropzone.classList.toggle("is-dragover", event === "dragenter" || event === "dragover");
        if (event === "drop" && e.dataTransfer.files.length) {
          fileInput.files = e.dataTransfer.files;
          fileLabel.textContent = fileInput.files[0].name;
        }
      });
    }

    if (history.state?.opmlResult) {
      const { message, invalid } = history.state.opmlResult;
      history.replaceState(null, "");
      if (invalid) dialog.showModal();
      notify(message, invalid ? "error" : "success");
    }

    $("btn-import-opml").addEventListener("click", (e) => withBusy(e.currentTarget, "导入中…", async () => {
      dialog.querySelector(".hb-dialog-feedback").textContent = "";
      let xml;
      if ($("opml-panel-file").hidden) {
        xml = xmlInput.value.trim();
        if (!xml) return notify("请先粘贴 OPML 内容", "error");
      } else {
        const file = fileInput.files[0];
        if (!file) return notify("请选择文件", "error");
        try {
          xml = (await file.text()).trim();
        } catch {
          return notify("无法读取文件，请重新选择", "error", dialog);
        }
        if (!xml) return notify("文件为空", "error", dialog);
      }
      const res = await postJSON("/api/feeds/opml/import", { xml });
      if (!res.ok) return notify(res.data.error || "导入失败", "error", dialog);
      const { added, updated, skipped, invalid, errors } = res.data;
      const summary = `新增 ${added}，更新 ${updated}，跳过 ${skipped}，无效 ${invalid}`;
      const message = [summary, ...errors].join("\n");
      if (!added && !updated) return notify(message, invalid ? "error" : "info", dialog);
      history.replaceState({ opmlResult: { message, invalid } }, "");
      dialog.close();
      const activeDialog = document.querySelector("dialog[open]");
      if (activeDialog) activeDialog.addEventListener("close", () => location.reload(), { once: true });
      else location.reload();
    }));
  }

  function initSettingsPage() {
    const form = $("settings-form");
    if (!form) return;
    const MASK = "••••••••••••";
    const val = (id) => $(id)?.value?.trim() ?? "";
    const readKey = (id) => {
      const inp = $(id);
      if (!inp || inp.dataset.masked === "true") return { api_key: "", clear_api_key: false };
      const raw = inp.value.trim();
      return (!raw && inp.dataset.configured === "true") ? { api_key: "", clear_api_key: true } : { api_key: raw, clear_api_key: false };
    };
    const profile = (name) => ({
      base_url: val(`llm-${name}-base-url`),
      model: val(`llm-${name}-model`),
      ...readKey(`llm-${name}-api-key`),
    });
    ["llm-general-api-key", "llm-translate-api-key"].forEach((id) => {
      const inp = $(id);
      inp?.addEventListener("focus", () => { if (inp.dataset.masked === "true") inp.select(); });
      inp?.addEventListener("input", () => { inp.dataset.masked = "false"; });
    });

    const unsavedHint = $("hb-unsaved-hint");
    const saveBtn = $("hb-save-btn");
    const excludesCount = $("hb-excludes-count");
    const syncExcludesCount = () => {
      if (!excludesCount) return;
      const n = val("editorial-excludes").split(/\n/).filter((s) => s.trim()).length;
      excludesCount.textContent = `${n} 条`;
      excludesCount.hidden = n === 0;
    };
    const markInvalid = (id) => {
      const el = $(id);
      if (!el) return;
      el.setAttribute("aria-invalid", "true");
      el.focus();
    };
    const settings = () => ({
      general: profile("general"),
      translate: profile("translate"),
      excludes: val("editorial-excludes").split(/\n/).map((s) => s.trim()).filter(Boolean),
      schedule_time: val("edition-schedule"),
      timezone: val("edition-timezone") || "Asia/Shanghai",
    });
    let savedSnap = JSON.stringify(settings());
    let saving = false;
    const isDirty = () => JSON.stringify(settings()) !== savedSnap;
    const syncDirty = () => {
      const dirty = isDirty();
      if (unsavedHint) unsavedHint.hidden = !dirty;
      if (saveBtn) saveBtn.disabled = saving || !dirty;
    };
    syncExcludesCount();
    syncDirty();
    form.addEventListener("input", (e) => {
      if (e.target instanceof Element) e.target.removeAttribute("aria-invalid");
      syncExcludesCount();
      syncDirty();
    });
    form.addEventListener("change", (e) => {
      if (e.target instanceof Element) e.target.removeAttribute("aria-invalid");
      syncDirty();
    });
    window.addEventListener("beforeunload", (e) => {
      if (!isDirty()) return;
      e.preventDefault();
      e.returnValue = "";
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (saving || !isDirty()) return;
      if (!form.reportValidity()) return;
      const submitted = settings();
      const { base_url, model, api_key } = submitted.general;
      if ((base_url || model || api_key || $("llm-general-api-key").dataset.masked === "true") && (!base_url || !model)) {
        markInvalid(base_url ? "llm-general-model" : "llm-general-base-url");
        return notify("请填写通用模型的接口地址与模型名称", "error");
      }
      saving = true;
      const res = await withBusy(saveBtn, "保存中…", () => postJSON("/api/settings", submitted));
      saving = false;
      if (res.ok) {
        for (const name of ["general", "translate"]) {
          const key = $(`llm-${name}-api-key`);
          const configured = Boolean(res.data.secret_status[name]);
          const current = readKey(key.id);
          const unchanged = current.api_key === submitted[name].api_key &&
            current.clear_api_key === submitted[name].clear_api_key;
          key.dataset.configured = String(configured);
          if (unchanged) {
            key.dataset.masked = String(configured);
            key.value = configured ? MASK : "";
          }
          submitted[name].api_key = "";
          submitted[name].clear_api_key = false;
        }
        savedSnap = JSON.stringify(submitted);
        syncExcludesCount();
        notify(isDirty() ? "已保存提交的设置，仍有未保存的修改" : "设置已保存", "success");
      } else {
        const msg = res.data.error || "保存失败";
        if (msg.includes("时区")) markInvalid("edition-timezone");
        else if (msg.includes("时间")) markInvalid("edition-schedule");
        else if (msg.includes("API 密钥")) markInvalid(msg.includes("翻译模型") ? "llm-translate-api-key" : "llm-general-api-key");
        else if (msg.includes("接口地址")) markInvalid(msg.includes("翻译模型") ? "llm-translate-base-url" : "llm-general-base-url");
        else if (msg.includes("通用模型")) markInvalid("llm-general-model");
        notify(msg, "error");
      }
      syncDirty();
    });

    form.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-test-profile]");
      if (!btn) return;
      const p = btn.dataset.testProfile;
      const res = await withBusy(btn, "测试中…", () => postJSON("/api/test/llm", { profile: p, ...profile(p) }));
      notify(res.ok ? "连接成功" : res.data.error || "连接失败", res.ok ? "success" : "error");
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (history.state?.refreshedTab !== undefined) {
      const { refreshedTab, scrollY } = history.state;
      history.replaceState(null, "");
      $(refreshedTab)?.click();
      window.scrollTo(0, scrollY);
      notify("已获取全文", "success");
    }
    initDialogs();
    initActions();
    const head = $("hb-edition-head");
    const btn = document.querySelector("[data-action='generate-edition']");
    const stageEl = $("hb-progress-stage");
    if (head?.dataset.lastError) {
      notify(head.dataset.lastError, "error");
      head.dataset.lastError = "";
      postJSON("/api/status/dismiss").catch(() => {});
    }
    if (btn?.dataset.busy === "true") pollEdition(head, btn, stageEl);
    document.querySelectorAll("[data-action='translate-full']:disabled").forEach(watchTranslation);
    initDigestReading();
    initFeedsPage();
    initSettingsPage();
  });

  window.addEventListener("pageshow", (e) => {
    if (!e.persisted) return;
    const h = $("hb-edition-head");
    const b = document.querySelector("[data-action='generate-edition']");
    const s = $("hb-progress-stage");
    if (b && b.disabled && !pollingEdition) setEditionBusy(h, b, s, false);
  });
})();
