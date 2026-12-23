(() => {
  const $ = (id) => document.getElementById(id);

  async function requestJSON(method, url, body) {
    const opts = body !== undefined
      ? { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : { method };
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({ ok: false, error: resp.statusText }));
    return { ok: resp.ok && data.ok !== false, status: resp.status, data };
  }
  const postJSON = (url, body = {}) => requestJSON("POST", url, body);

  function notify(title, category = "info") {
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

  function confirmDialog({ title = "确认", message = "", confirmText = "确认", danger = false } = {}) {
    const dlg = $("hb-confirm-dialog");
    if (!dlg) return Promise.resolve(false);
    $("hb-confirm-title").textContent = title;
    $("hb-confirm-message").textContent = message;
    const okBtn = $("hb-confirm-ok");
    okBtn.textContent = confirmText;
    danger ? okBtn.setAttribute("data-variant", "destructive") : okBtn.removeAttribute("data-variant");
    return new Promise((resolve) => {
      const done = (res) => {
        dlg.removeEventListener("click", onClick);
        dlg.removeEventListener("cancel", onCancel);
        if (dlg.open) dlg.close();
        resolve(res);
      };
      const onClick = (e) => {
        const b = e.target.closest("[data-confirm-answer]");
        if (b) done(b.dataset.confirmAnswer === "true");
      };
      const onCancel = (e) => { e.preventDefault(); done(false); };
      dlg.addEventListener("click", onClick);
      dlg.addEventListener("cancel", onCancel);
      dlg.showModal();
      $("hb-confirm-cancel")?.focus();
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
    $("hb-add-feed-dialog")?.addEventListener("close", () => {
      $("add-feed-form")?.reset();
      const box = $("feed-discover-results");
      if (box) { box.innerHTML = ""; box.hidden = true; }
    });
    $("hb-opml-dialog")?.addEventListener("close", () => {
      const xml = $("opml-xml-input");
      if (xml) xml.value = "";
      const fi = $("opml-file-input");
      if (fi) fi.value = "";
      const fl = $("hb-opml-file-label");
      if (fl) fl.textContent = "将 OPML 文件拖放到此处，或点击选择";
    });
  }

  let elapsedTimer = null;
  let startedAtMs = 0;
  let editionPoller = null;

  function createPoller(fn, intervalMs) {
    let timer = null;
    const stop = () => { if (timer) { clearInterval(timer); timer = null; } };
    return {
      running: () => timer !== null,
      start: () => { if (!timer) timer = setInterval(fn, intervalMs); },
      stop,
    };
  }

  const fmtElapsed = (ms) => {
    const s = Math.max(0, Math.floor(ms / 1000));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  };

  function stopElapsed() {
    if (elapsedTimer) { clearInterval(elapsedTimer); elapsedTimer = null; }
  }

  function startElapsed(iso) {
    const el = $("hb-progress-elapsed");
    if (!el) return;
    if (iso) { const t = Date.parse(iso); startedAtMs = Number.isNaN(t) ? Date.now() : t; }
    else if (!startedAtMs) startedAtMs = Date.now();
    el.hidden = false;
    el.textContent = fmtElapsed(Date.now() - startedAtMs);
    if (!elapsedTimer) elapsedTimer = setInterval(() => { el.textContent = fmtElapsed(Date.now() - startedAtMs); }, 1000);
  }

  function setRefreshBtn(btn, busy) {
    if (!btn) return;
    btn.disabled = busy;
    btn.dataset.busy = busy ? "true" : "false";
    const text = busy ? "更新中" : (btn.dataset.idleLabel || "更新日报");
    const lbl = btn.querySelector(".hb-btn-label");
    lbl ? (lbl.textContent = text) : (btn.textContent = text);
  }

  let editionVisibilityHandler = null;

  function updateStrip(strip, { mode, stageText = "", stepIndex = 0, startedAt = "" }) {
    if (!strip) return;
    const stageEl = $("hb-progress-stage");
    const elapsedEl = $("hb-progress-elapsed");
    const stepsEl = $("hb-progress-steps");
    const errActions = $("hb-progress-error-actions");
    if (mode === "hidden") {
      strip.hidden = true;
      strip.classList.remove("is-error", "is-done");
      stopElapsed();
      startedAtMs = 0;
      return;
    }
    strip.hidden = false;
    const isErr = mode === "error";
    const isDone = mode === "done";
    strip.classList.toggle("is-error", isErr);
    strip.classList.toggle("is-done", isDone);
    if (stageEl) stageEl.textContent = stageText || (isErr ? "更新失败" : isDone ? "日报已生成" : "正在更新");
    if (stepsEl) {
      stepsEl.hidden = isErr;
      if (!isErr) stepsEl.querySelectorAll("[data-step-idx]").forEach((n) => {
        const i = Number(n.dataset.stepIdx || 0);
        const done = isDone || stepIndex > i;
        const active = !isDone && stepIndex === i;
        n.classList.toggle("is-done", done);
        n.classList.toggle("is-active", active);
        active ? n.setAttribute("aria-current", "step") : n.removeAttribute("aria-current");
      });
    }
    if (elapsedEl && isErr) elapsedEl.hidden = true;
    if (errActions) errActions.hidden = !isErr;
    (isErr || isDone) ? (stopElapsed(), isErr && (startedAtMs = 0)) : startElapsed(startedAt);
  }

  function pollEdition(btn, strip) {
    if (editionPoller?.running()) return;
    const stopAll = () => {
      editionPoller?.stop();
      if (editionVisibilityHandler) {
        document.removeEventListener("visibilitychange", editionVisibilityHandler);
        editionVisibilityHandler = null;
      }
    };
    const tick = async () => {
      if (document.hidden) return;
      const res = await requestJSON("GET", "/api/status");
      if (!res.ok) return;
      const st = res.data;
      if (st.state !== "idle") {
        setRefreshBtn(btn, true);
        updateStrip(strip, { mode: "busy", stageText: st.stage || "正在更新", stepIndex: Number(st.step_index || 1), startedAt: st.started_at || "" });
        return;
      }
      stopAll();
      if (st.last_error) {
        setRefreshBtn(btn, false);
        updateStrip(strip, { mode: "error", stageText: st.last_error });
      } else if (st.last_result === "empty" || st.last_result === "no_signal") {
        setRefreshBtn(btn, false);
        updateStrip(strip, { mode: "hidden" });
        notify(st.last_result === "empty" ? "暂无新内容" : "暂无可入选的新内容", "info");
      } else {
        updateStrip(strip, { mode: "done", stageText: "日报已生成", stepIndex: 4 });
        const target = st.latest_edition_id ? `/editions/${st.latest_edition_id}` : "/";
        setTimeout(() => { window.location.href = target; }, 350);
      }
    };
    editionPoller = createPoller(tick, 1000);
    editionVisibilityHandler = () => {
      if (!document.hidden) {
        const el = $("hb-progress-elapsed");
        if (el && startedAtMs) el.textContent = fmtElapsed(Date.now() - startedAtMs);
        tick();
      }
    };
    document.addEventListener("visibilitychange", editionVisibilityHandler);
    editionPoller.start();
  }

  function setExcludeUI(btn, excluded, rule = "") {
    const entryId = btn.dataset.entryId;
    const itemEl = btn.closest(".hb-item");
    const actionsEl = btn.closest(".hb-item-actions");
    if (itemEl && actionsEl) {
      itemEl.classList.toggle("is-excluded", excluded);
      const next = makeEl("button", "hb-mute-btn", excluded ? "撤销" : "不感兴趣");
      next.type = "button";
      next.dataset.action = excluded ? "undo-exclude" : "exclude-entry";
      next.dataset.entryId = entryId;
      if (excluded) next.dataset.rule = rule;
      actionsEl.replaceChildren(...(excluded ? [makeEl("span", "hb-mute-label", `已减少同类：${rule}`), next] : [next]));
    } else {
      btn.disabled = false;
      btn.textContent = excluded ? "已减少同类 · 撤销" : "不感兴趣";
      btn.dataset.action = excluded ? "undo-exclude" : "exclude-entry";
      excluded ? (btn.dataset.rule = rule) : delete btn.dataset.rule;
    }
  }

  const translationPollers = new Map();

  function applyTranslatedTitle(zhTitle) {
    if (!zhTitle || document.querySelector(".hb-source-list") || $("entry-panel-summary")) return;
    const h1 = $("entry-page-title");
    const sub = $("entry-page-subtitle");
    if (h1 && h1.textContent.trim() !== zhTitle) h1.textContent = zhTitle;
    if (sub) sub.hidden = sub.textContent.trim() === zhTitle;
  }

  function watchTranslation(eid, { graceTicks = 0 } = {}) {
    const key = String(eid);
    if (translationPollers.has(key)) return;
    const box = $(`full-translation-box-${eid}`) || $("full-translation-box");
    const hint = $(`translation-empty-hint-${eid}`) || $("translation-empty-hint");
    const btn = document.querySelector(`[data-action='translate-full'][data-entry-id='${eid}']`);
    if (!box) return;
    let remainingGrace = graceTicks;
    const poller = createPoller(async () => {
      if (document.hidden) return;
      const res = await requestJSON("GET", `/api/entries/${eid}/translation`);
      if (!res.ok) return;
      if (res.data.ready) {
        poller.stop();
        translationPollers.delete(key);
        box.innerHTML = res.data.safe_translation_html || "";
        box.hidden = false;
        if (hint) hint.hidden = true;
        applyTranslatedTitle(res.data.zh_title || "");
        if (btn) { btn.disabled = false; btn.textContent = "生成译文"; delete btn.dataset.translating; }
        return;
      }
      if (res.data.translating) {
        remainingGrace = 0;
        if (btn) { btn.disabled = true; btn.textContent = "翻译中…"; btn.dataset.translating = "true"; }
        return;
      }
      if (remainingGrace > 0) {
        remainingGrace -= 1;
        return;
      }
      poller.stop();
      translationPollers.delete(key);
      if (btn) { btn.disabled = false; btn.textContent = "生成译文"; delete btn.dataset.translating; }
    }, 1500);
    translationPollers.set(key, poller);
    poller.start();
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

      if (e.target.closest("[data-action='dismiss-status']")) {
        updateStrip($("hb-progress-strip"), { mode: "hidden" });
        postJSON("/api/status/dismiss").catch(() => {});
        return;
      }
      if (e.target.closest("[data-action='retry-edition']")) {
        document.querySelector("[data-action='generate-edition']")?.click();
        return;
      }

      const genBtn = e.target.closest("[data-action='generate-edition']");
      if (genBtn) {
        const strip = $("hb-progress-strip");
        startedAtMs = Date.now();
        setRefreshBtn(genBtn, true);
        updateStrip(strip, { mode: "busy", stageText: "正在刷新订阅", stepIndex: 1, startedAt: new Date(startedAtMs).toISOString() });
        const res = await postJSON("/api/editions/generate", { sync_first: true });
        if (res.ok || res.status === 409) pollEdition(genBtn, strip);
        else { setRefreshBtn(genBtn, false); updateStrip(strip, { mode: "error", stageText: res.data.error || "更新失败" }); }
        return;
      }

      const ftBtn = e.target.closest("[data-action='fetch-fulltext']");
      if (ftBtn) {
        const eid = ftBtn.dataset.entryId;
        const res = await withBusy(ftBtn, "获取中…", () => postJSON(`/api/entries/${eid}/fetch-fulltext`, {}));
        if (res.ok && res.data.updated) {
          const box = $(`original-content-box-${eid}`) || $("original-content-box");
          if (box && res.data.safe_content_html) box.innerHTML = res.data.safe_content_html;
          const st = $(`entry-fulltext-status-${eid}`) || $("entry-fulltext-status");
          if (st) { st.textContent = "全文"; st.hidden = false; }
          const tBox = $(`full-translation-box-${eid}`) || $("full-translation-box");
          const tHint = $(`translation-empty-hint-${eid}`) || $("translation-empty-hint");
          if (tBox) { tBox.innerHTML = ""; tBox.hidden = true; }
          if (tHint) {
            tHint.hidden = false;
            watchTranslation(eid, { graceTicks: 2 });
          }
          notify("已获取全文", "success");
        } else notify(res.ok ? (res.data.message || "已是完整内容") : (res.data.error || "未能获取全文"), res.ok ? "info" : "error");
        return;
      }

      const transBtn = e.target.closest("[data-action='translate-full']");
      if (transBtn) {
        const eid = transBtn.dataset.entryId;
        const box = $(`full-translation-box-${eid}`) || $("full-translation-box");
        const hint = $(`translation-empty-hint-${eid}`) || $("translation-empty-hint");
        const res = await withBusy(transBtn, "翻译中…", () => postJSON(`/api/entries/${eid}/translate`, {}));
        if (res.ok && box) {
          box.innerHTML = res.data.safe_translation_html || res.data.translation || "";
          box.hidden = false;
          if (hint) hint.hidden = true;
          applyTranslatedTitle(res.data.zh_title || "");
        } else notify(res.data.error || "未能生成译文，请稍后重试", "error");
        return;
      }

      const syncBtn = e.target.closest("[data-action='sync-feed']");
      if (syncBtn) {
        const res = await withBusy(syncBtn, "刷新中…", () => postJSON(`/api/feeds/${syncBtn.dataset.feedId}/sync`, {}));
        if (res.ok) {
          if (res.data.feeds_failed) notify("刷新异常", "error");
          else if (res.data.inserted > 0) notify(`已刷新，新增 ${res.data.inserted} 篇文章`, "success");
          else notify("已是最新", "info");
          if (res.data.inserted > 0 || res.data.feeds_failed > 0) setTimeout(() => location.reload(), 900);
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
        const ok = await confirmDialog({ title: "删除订阅", message: `将删除「${delBtn.dataset.feedTitle || "该订阅"}」及其已收录的文章，此操作无法撤销。`, confirmText: "删除", danger: true });
        if (!ok) return;
        delBtn.disabled = true;
        const res = await requestJSON("DELETE", `/api/feeds/${delBtn.dataset.feedId}`);
        if (res.ok) location.reload();
        else { delBtn.disabled = false; notify(res.data.error || "删除失败", "error"); }
        return;
      }

      const exBtn = e.target.closest("[data-action='exclude-entry']");
      if (exBtn) {
        const res = await withBusy(exBtn, "处理中…", () => postJSON(`/api/entries/${exBtn.dataset.entryId}/exclude`, {}));
        if (res.ok) {
          const rule = res.data.rule || "";
          notify(res.data.added ? `已过滤同类：${rule}` : "已在过滤规则中", res.data.added ? "success" : "info");
          setExcludeUI(exBtn, true, rule);
        } else notify(res.data.error || "操作失败", "error");
        return;
      }

      const undoBtn = e.target.closest("[data-action='undo-exclude']");
      if (undoBtn) {
        const rule = undoBtn.dataset.rule || "";
        undoBtn.disabled = true;
        const res = await postJSON("/api/excludes/remove", { rule });
        if (res.ok) { notify("已撤销", "info"); setExcludeUI(undoBtn, false); }
        else { undoBtn.disabled = false; notify(res.data.error || "撤销失败", "error"); }
      }
    });

    document.addEventListener("change", async (e) => {
      if (e.target.matches("[data-auto-submit='true']")) { e.target.form?.submit(); return; }
      const ed = e.target.closest(".select[data-action='switch-edition']");
      if (ed) { const id = readSelectValue(ed, e); if (id) location.href = `/editions/${encodeURIComponent(id)}`; return; }
      const ft = e.target.closest("[data-action='feed-fulltext']");
      if (ft) {
        const fetchFulltext = ft.checked;
        ft.disabled = true;
        const res = await requestJSON("PATCH", `/api/feeds/${ft.dataset.feedId}`, { fetch_fulltext: fetchFulltext });
        ft.disabled = false;
        if (!res.ok) { ft.checked = !fetchFulltext; notify(res.data.error || "更新失败", "error"); }
        return;
      }
      const tg = e.target.closest("[data-action='feed-enabled']");
      if (tg) {
        const enabled = tg.checked;
        tg.disabled = true;
        const res = await requestJSON("PATCH", `/api/feeds/${tg.dataset.feedId}`, { enabled });
        tg.disabled = false;
        if (!res.ok) { tg.checked = !enabled; notify(res.data.error || "更新失败", "error"); }
        else { const row = tg.closest("tr"); if (row) row.dataset.enabled = String(enabled); }
      }
    });
  }

  function initDigestToc() {
    const toc = $("hb-digest-toc");
    if (!toc) return;
    const mq = matchMedia("(min-width: 1280px)");
    const sync = () => { toc.open = mq.matches; };
    sync();
    mq.addEventListener("change", sync);
    const links = Array.from(toc.querySelectorAll("a[href^='#item-']"));
    if (!links.length || !("IntersectionObserver" in window)) return;
    let activeId = null;
    const topOffset = (document.querySelector(".hb-header")?.offsetHeight || 56) + 16;
    const obs = new IntersectionObserver((entries) => {
      const vis = entries.filter((x) => x.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
      const id = vis[0]?.target.id;
      if (id && id !== activeId) {
        activeId = id;
        links.forEach((a) => a.classList.toggle("is-current", a.getAttribute("href") === `#${id}`));
      }
    }, { rootMargin: `-${topOffset}px 0px -65% 0px`, threshold: 0 });
    links.forEach((a) => { const t = $(a.getAttribute("href").slice(1)); if (t) obs.observe(t); });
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
      const orig = addBtn ? addBtn.textContent : "";
      if (addBtn) { addBtn.disabled = true; addBtn.textContent = "添加中…"; }
      let res;
      try {
        res = await postJSON("/api/feeds", { url: urlVal(), auto_discover: true });
      } catch (_) {
        if (addBtn) { addBtn.disabled = false; addBtn.textContent = orig; }
        return notify("添加失败", "error");
      }
      if (res.ok) { location.reload(); return; }
      if (addBtn) { addBtn.disabled = false; addBtn.textContent = orig; }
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
    let syncAllPoller = null;
    const pollSyncAll = (btn) => {
      if (!btn || syncAllPoller?.running()) return;
      const label = btn.querySelector(".hb-btn-label");
      btn.disabled = true;
      btn.dataset.busy = "true";
      if (label) label.textContent = "刷新中…";
      syncAllPoller = createPoller(async () => {
        if (document.hidden) return;
        const st = await requestJSON("GET", "/api/status");
        if (st.ok && st.data.state === "idle") {
          syncAllPoller.stop();
          location.reload();
        }
      }, 1200);
      syncAllPoller.start();
    };
    if (syncAllBtn?.dataset.busy === "true") pollSyncAll(syncAllBtn);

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
      if (res.ok && !res.data.started) { location.reload(); return; }
      pollSyncAll(syncAllBtn);
    });

    const dz = $("hb-opml-dropzone"), fi = $("opml-file-input"), fl = $("hb-opml-file-label");
    let dropped = null;
    $("hb-opml-dialog")?.addEventListener("close", () => { dropped = null; });
    fi?.addEventListener("change", () => { dropped = fi.files?.[0] || null; if (dropped && fl) fl.textContent = dropped.name; });
    if (dz) {
      ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("is-dragover"); }));
      ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("is-dragover"); }));
      dz.addEventListener("drop", (e) => { const f = e.dataTransfer?.files?.[0]; if (f) { dropped = f; if (fl) fl.textContent = f.name; } });
    }

    $("btn-import-opml-file")?.addEventListener("click", async () => {
      const f = dropped || fi?.files?.[0];
      if (!f) return notify("请选择文件", "error");
      const xml = (await f.text()).trim();
      if (!xml) return notify("文件为空", "error");
      const res = await postJSON("/api/feeds/opml/import", { xml });
      if (res.ok) location.reload();
      else notify(res.data.error || "导入失败", "error");
    });

    $("btn-import-opml-text")?.addEventListener("click", async () => {
      const xml = $("opml-xml-input")?.value?.trim();
      if (!xml) return notify("请先粘贴 OPML 内容", "error");
      const res = await postJSON("/api/feeds/opml/import", { xml });
      if (res.ok) location.reload();
      else notify(res.data.error || "导入失败", "error");
    });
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
    const setKey = (id, ok) => {
      const inp = $(id);
      if (!inp) return;
      inp.dataset.configured = inp.dataset.masked = ok ? "true" : "false";
      inp.value = ok ? MASK : "";
    };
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
    const snapshot = () => JSON.stringify([
      val("llm-general-base-url"),
      val("llm-general-model"),
      $("llm-general-api-key")?.value ?? "",
      $("llm-general-api-key")?.dataset.masked ?? "",
      val("llm-translate-base-url"),
      val("llm-translate-model"),
      $("llm-translate-api-key")?.value ?? "",
      $("llm-translate-api-key")?.dataset.masked ?? "",
      $("editorial-excludes")?.value ?? "",
      val("edition-schedule"),
      val("edition-timezone"),
    ]);
    let savedSnap = snapshot();
    const isDirty = () => snapshot() !== savedSnap;
    const syncDirty = () => {
      const dirty = isDirty();
      if (unsavedHint) unsavedHint.hidden = !dirty;
      if (saveBtn) saveBtn.disabled = !dirty;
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
      const base = val("llm-general-base-url"), model = val("llm-general-model");
      if (!base || !model) { markInvalid(base ? "llm-general-model" : "llm-general-base-url"); return notify("请填写通用模型的接口地址与模型名称", "error"); }
      const res = await postJSON("/api/settings", {
        general: { base_url: base, model, ...readKey("llm-general-api-key") },
        translate: { base_url: val("llm-translate-base-url"), model: val("llm-translate-model"), ...readKey("llm-translate-api-key") },
        excludes: val("editorial-excludes").split(/\n/).map((s) => s.trim()).filter(Boolean),
        schedule_time: val("edition-schedule") || "08:00",
        timezone: val("edition-timezone") || "Asia/Shanghai",
      });
      if (res.ok) {
        setKey("llm-general-api-key", !!res.data.secret_status?.general);
        setKey("llm-translate-api-key", !!res.data.secret_status?.translate);
        savedSnap = snapshot();
        syncExcludesCount();
        syncDirty();
        notify("设置已保存", "success");
      } else {
        const msg = res.data.error || "保存失败";
        if (msg.includes("时区")) markInvalid("edition-timezone");
        else if (msg.includes("时间")) markInvalid("edition-schedule");
        else if (msg.includes("通用模型")) markInvalid("llm-general-model");
        else if (msg.includes("接口地址")) markInvalid("llm-general-base-url");
        notify(msg, "error");
      }
    });

    form.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-test-profile]");
      if (!btn) return;
      const p = btn.dataset.testProfile;
      const res = await withBusy(btn, "测试中…", () => postJSON("/api/test/llm", { profile: p, base_url: val(`llm-${p}-base-url`), model: val(`llm-${p}-model`), ...readKey(`llm-${p}-api-key`) }));
      notify(res.ok ? "连接成功" : res.data.error || "连接失败", res.ok ? "success" : "error");
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initDialogs();
    initActions();
    const btn = document.querySelector("[data-action='generate-edition']");
    const strip = $("hb-progress-strip");
    if (btn?.dataset.busy === "true") { startElapsed(strip?.dataset.startedAt || ""); pollEdition(btn, strip); }
    document.querySelectorAll("[data-action='translate-full'][data-translating='true']").forEach((b) => {
      if (b.dataset.entryId) watchTranslation(b.dataset.entryId);
    });
    initDigestToc();
    initFeedsPage();
    initSettingsPage();
  });

  window.addEventListener("pageshow", (e) => {
    if (!e.persisted) return;
    const b = document.querySelector("[data-action='generate-edition']");
    const s = $("hb-progress-strip");
    if (b && b.disabled && !editionPoller?.running()) {
      setRefreshBtn(b, false);
      if (s && !s.classList.contains("is-error")) updateStrip(s, { mode: "hidden" });
    }
  });
})();
