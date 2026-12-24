(function () {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const people = q => fetch("/api/employees?q=" + encodeURIComponent(q)).then(r => r.ok ? r.json() : []);

  // Dropdowns: app switcher, notifications, account menu
  const toggles = [[$("#appsBtn"), $("#switcher")], ...$$(".topbar .menu").map(m => [$("button", m), m])];
  toggles.forEach(([btn, panel]) => btn && btn.addEventListener("click", e => {
    e.stopPropagation();
    const open = !panel.classList.contains("open");
    toggles.forEach(([b, p]) => { p.classList.remove("open"); b && b.setAttribute("aria-expanded", false); });
    panel.classList.toggle("open", open);
    btn.setAttribute("aria-expanded", open);
  }));
  toggles.forEach(([, panel]) => panel && panel.addEventListener("click", e => e.stopPropagation()));
  document.addEventListener("click", () => toggles.forEach(([b, p]) => { if (p) { p.classList.remove("open"); b && b.setAttribute("aria-expanded", false); } }));
  document.addEventListener("keydown", e => { if (e.key === "Escape") document.body.click(); });

  // Org chart: drag a person from the side list onto a level.
  $$("[data-drag-emp]").forEach(card => card.addEventListener("dragstart", e => {
    e.dataTransfer.setData("text/plain", card.dataset.dragEmp);
    e.dataTransfer.effectAllowed = "copy";
  }));
  $$("[data-drop-node]").forEach(zone => {
    zone.addEventListener("dragover", e => { e.preventDefault(); zone.classList.add("drop-on"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("drop-on"));
    zone.addEventListener("drop", async e => {
      e.preventDefault(); zone.classList.remove("drop-on");
      const body = new URLSearchParams({ action: "add_member", node_id: zone.dataset.dropNode,
        employee_id: e.dataTransfer.getData("text/plain"), _csrf: $("meta[name=csrf-token]").content });
      await fetch(location.href, { method: "POST", body });
      location.reload();
    });
  });
  // Filter the side list
  const empFilter = $("#empFilter");
  empFilter && empFilter.addEventListener("input", () => {
    const q = empFilter.value.toLowerCase();
    $$("[data-drag-emp]").forEach(c => c.hidden = q && !c.textContent.toLowerCase().includes(q));
  });

  // Org chart: click-to-view covered employees modal per HOD level
  const orgEmpModal = $("#orgEmpModal");
  if (orgEmpModal) {
    const modalTitle = $("#orgEmpModalTitle");
    const modalMeta = $("#orgEmpModalMeta");
    const modalSearch = $("#orgEmpSearch");
    const modalBody = $("#orgEmpTableBody");
    const modalEmpty = $("#orgEmpEmpty");
    const modalTabs = $("#orgEmpSourceTabs");
    let modalEmps = [], activeSrc = "all";

    const renderModalRows = () => {
      const q = (modalSearch?.value || "").trim().toLowerCase();
      const rows = modalEmps.filter(e => {
        if (activeSrc !== "all" && (e.source || "").toLowerCase() !== activeSrc) return false;
        if (!q) return true;
        return (`${e.id} ${e.name} ${e.designation} ${e.department}`).toLowerCase().includes(q);
      });
      modalBody.innerHTML = rows.map(e => {
        const srcLabel = e.source === "associates" ? "Associates" : (e.source === "staff" ? "Staff" : (e.source || "Manual"));
        return `<tr><td class="mono">${esc(e.id)}</td><td><b>${esc(e.name)}</b></td><td>${esc(e.designation || "-")}</td><td>${esc(e.department || "-")}</td><td><span class="badge">${esc(srcLabel)}</span></td></tr>`;
      }).join("");
      if (modalEmpty) modalEmpty.hidden = rows.length > 0;
    };

    $$("[data-view-node-emps]").forEach(btn => btn.addEventListener("click", async () => {
      modalTitle.textContent = "Loading…";
      modalMeta.textContent = "";
      modalBody.innerHTML = "";
      if (modalEmpty) modalEmpty.hidden = true;
      if (modalSearch) modalSearch.value = "";
      activeSrc = "all";
      $$("button[data-src]", modalTabs).forEach(b => b.classList.toggle("on", b.dataset.src === "all"));
      orgEmpModal.showModal();
      const res = await fetch(btn.dataset.viewNodeEmps);
      if (!res.ok) {
        modalTitle.textContent = "Could not load employees";
        return;
      }
      const data = await res.json();
      modalEmps = data.employees || [];
      modalTitle.textContent = `${data.label} — ${data.counts?.total ?? modalEmps.length} employees`;
      const parts = [];
      if (data.departments?.length) parts.push("Dept: " + data.departments.join(", "));
      if (data.counts?.staff) parts.push(`${data.counts.staff} Staff`);
      if (data.counts?.associates) parts.push(`${data.counts.associates} Associates`);
      modalMeta.textContent = parts.join(" · ");
      $$("button[data-src]", modalTabs).forEach(b => {
        const s = b.dataset.src;
        if (s === "all") b.textContent = `All (${data.counts?.total ?? modalEmps.length})`;
        else if (s === "staff") b.textContent = `Staff (${data.counts?.staff ?? 0})`;
        else if (s === "associates") b.textContent = `Associates (${data.counts?.associates ?? 0})`;
      });
      renderModalRows();
    }));

    modalSearch && modalSearch.addEventListener("input", renderModalRows);
    modalTabs && modalTabs.addEventListener("click", e => {
      const btn = e.target.closest("button[data-src]");
      if (!btn) return;
      activeSrc = btn.dataset.src;
      $$("button[data-src]", modalTabs).forEach(b => b.classList.toggle("on", b === btn));
      renderModalRows();
    });
    $("#orgEmpModalClose")?.addEventListener("click", () => orgEmpModal.close());
    orgEmpModal.addEventListener("click", e => { if (e.target === orgEmpModal) orgEmpModal.close(); });
  }

  // Org chart: scroll (left/right + synced top bar), drag-to-pan, and +/- zoom controls.
  const orgScroll = $("#orgScroll"), orgStage = $("#orgStage"), orgCanvas = $("#orgCanvas");
  if (orgScroll && orgStage && orgCanvas) {
    const MIN_ZOOM = 0.3, MAX_ZOOM = 1.6, STEP_ZOOM = 0.1;
    const zoomKey = "orgZoom:" + location.pathname;
    const scrollKey = "orgScroll:" + location.pathname;
    const btnOut = $("#orgZoomOut"), btnIn = $("#orgZoomIn"), btnReset = $("#orgZoomReset"), btnFit = $("#orgZoomFit");
    const btnLeft = $("#orgScrollLeft"), btnRight = $("#orgScrollRight");
    const topScroll = $("#orgTopScroll"), topScrollInner = $("#orgTopScrollInner");

    let scale = parseFloat(sessionStorage.getItem(zoomKey) || "1");
    if (!Number.isFinite(scale) || scale < MIN_ZOOM || scale > MAX_ZOOM) scale = 1;
    let syncingScroll = false;

    const updateScrollControls = () => {
      const hasHoriz = orgScroll.scrollWidth > orgScroll.clientWidth + 2;
      if (topScroll && topScrollInner) {
        topScroll.hidden = !hasHoriz;
        topScrollInner.style.width = orgScroll.scrollWidth + "px";
        if (!syncingScroll) topScroll.scrollLeft = orgScroll.scrollLeft;
      }
      if (btnLeft) btnLeft.disabled = !hasHoriz || orgScroll.scrollLeft <= 1;
      if (btnRight) btnRight.disabled = !hasHoriz || (orgScroll.scrollLeft + orgScroll.clientWidth >= orgScroll.scrollWidth - 1);
    };

    const syncStage = () => {
      orgStage.style.width = Math.ceil(orgCanvas.offsetWidth * scale) + "px";
      orgStage.style.height = Math.ceil(orgCanvas.offsetHeight * scale) + "px";
      updateScrollControls();
    };

    const updateButtons = () => {
      if (btnReset) btnReset.textContent = Math.round(scale * 100) + "%";
      if (btnOut) btnOut.disabled = scale <= MIN_ZOOM + 0.001;
      if (btnIn) btnIn.disabled = scale >= MAX_ZOOM - 0.001;
      updateScrollControls();
    };

    const setZoom = (nextScale, anchor) => {
      const clamped = Math.round(Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, nextScale)) * 100) / 100;
      const prevScale = scale;
      const vpRect = orgScroll.getBoundingClientRect();
      const ax = anchor ? anchor.clientX : vpRect.left + vpRect.width / 2;
      const ay = anchor ? anchor.clientY : vpRect.top + vpRect.height / 2;
      const prevStage = orgStage.getBoundingClientRect();
      const ux = (ax - prevStage.left) / prevScale;
      const uy = (ay - prevStage.top) / prevScale;

      scale = clamped;
      orgCanvas.style.transform = `scale(${scale})`;
      syncStage();
      updateButtons();
      sessionStorage.setItem(zoomKey, String(scale));

      const nextStage = orgStage.getBoundingClientRect();
      orgScroll.scrollLeft += (ux * scale) - (ax - nextStage.left);
      orgScroll.scrollTop += (uy * scale) - (ay - nextStage.top);
      updateScrollControls();
    };

    orgCanvas.style.transform = `scale(${scale})`;
    syncStage();
    updateButtons();

    try {
      const savedPos = JSON.parse(sessionStorage.getItem(scrollKey) || "null");
      if (savedPos && typeof savedPos.left === "number") {
        orgScroll.scrollLeft = savedPos.left;
        orgScroll.scrollTop = savedPos.top || 0;
        updateScrollControls();
      }
    } catch (_) {}

    window.addEventListener("beforeunload", () => {
      sessionStorage.setItem(scrollKey, JSON.stringify({ left: orgScroll.scrollLeft, top: orgScroll.scrollTop }));
    });

    if (typeof ResizeObserver !== "undefined") {
      new ResizeObserver(syncStage).observe(orgCanvas);
      new ResizeObserver(updateScrollControls).observe(orgScroll);
    }
    window.addEventListener("resize", updateScrollControls);

    orgScroll.addEventListener("scroll", () => {
      if (syncingScroll) return;
      syncingScroll = true;
      if (topScroll) topScroll.scrollLeft = orgScroll.scrollLeft;
      updateScrollControls();
      syncingScroll = false;
    });
    topScroll && topScroll.addEventListener("scroll", () => {
      if (syncingScroll) return;
      syncingScroll = true;
      orgScroll.scrollLeft = topScroll.scrollLeft;
      updateScrollControls();
      syncingScroll = false;
    });

    btnLeft && btnLeft.addEventListener("click", () => orgScroll.scrollBy({ left: -Math.max(240, orgScroll.clientWidth * 0.45), behavior: "smooth" }));
    btnRight && btnRight.addEventListener("click", () => orgScroll.scrollBy({ left: Math.max(240, orgScroll.clientWidth * 0.45), behavior: "smooth" }));
    btnOut && btnOut.addEventListener("click", () => setZoom(scale - STEP_ZOOM));
    btnIn && btnIn.addEventListener("click", () => setZoom(scale + STEP_ZOOM));
    btnReset && btnReset.addEventListener("click", () => setZoom(1));
    btnFit && btnFit.addEventListener("click", () => {
      const natW = orgCanvas.offsetWidth, natH = orgCanvas.offsetHeight;
      if (!natW || !natH) return;
      const availW = Math.max(200, orgScroll.clientWidth - 4);
      const availH = Math.max(200, orgScroll.clientHeight - 4);
      setZoom(Math.min(1, availW / natW, availH / natH));
      orgScroll.scrollTo({ left: 0, top: 0 });
    });

    // Ctrl+Wheel zooms; Shift+Wheel (or Wheel when no vertical scroll) scrolls left/right
    orgScroll.addEventListener("wheel", e => {
      if (e.ctrlKey) {
        e.preventDefault();
        setZoom(scale + (e.deltaY < 0 ? STEP_ZOOM : -STEP_ZOOM), e);
        return;
      }
      const hasHoriz = orgScroll.scrollWidth > orgScroll.clientWidth + 2;
      const noVert = orgScroll.scrollHeight <= orgScroll.clientHeight + 2;
      if (hasHoriz && (e.shiftKey || (noVert && Math.abs(e.deltaY) > Math.abs(e.deltaX)))) {
        e.preventDefault();
        orgScroll.scrollLeft += e.deltaY;
      }
    }, { passive: false });

    // Drag empty background inside orgScroll to pan smoothly left/right/up/down
    let pan = null;
    orgScroll.addEventListener("mousedown", e => {
      if (e.button !== 0) return;
      if (e.target.closest(".org-box, button, a, input, select, textarea, summary, label, form")) return;
      pan = { x: e.clientX, y: e.clientY, left: orgScroll.scrollLeft, top: orgScroll.scrollTop };
      orgScroll.classList.add("is-panning");
    });
    window.addEventListener("mousemove", e => {
      if (!pan) return;
      orgScroll.scrollLeft = pan.left - (e.clientX - pan.x);
      orgScroll.scrollTop = pan.top - (e.clientY - pan.y);
    });
    window.addEventListener("mouseup", () => {
      if (!pan) return;
      pan = null;
      orgScroll.classList.remove("is-panning");
    });
  }

  // Employee pickers: <input data-emp> gets live suggestions; the value is the employee ID.
  let pickerId = 0;
  function wirePicker(input) {
    if (input.dataset.wired) return;
    input.dataset.wired = 1;
    const dl = document.createElement("datalist");
    dl.id = "emp-dl-" + (++pickerId);
    input.setAttribute("list", dl.id);
    input.after(dl);
    input.addEventListener("input", debounce(async () => {
      const q = input.value.trim();
      if (q.length < 2) return;
      const list = await people(q);
      dl.innerHTML = list.map(p => `<option value="${esc(p.id)}">${esc(p.name)} — ${esc(p.designation)}, ${esc(p.department)}</option>`).join("");
    }, 200));
  }
  $$("input[data-emp]").forEach(wirePicker);

  // Repeaters: <div data-repeater> with a <template>, [data-add] and [data-remove] buttons.
  $$("[data-repeater]").forEach(rep => {
    const tpl = $("template", rep), body = $("[data-rows]", rep), max = +rep.dataset.max || 999;
    const renumber = () => $$("[data-row]", body).forEach((row, i) => $$(".rownum", row).forEach(n => n.textContent = i + 1));
    const wire = row => {
      $$("input[data-emp]", row).forEach(wirePicker);
      $$("[data-switch]", row).forEach(applySwitch);
      $$("input[type='datetime-local']", row).forEach(wireDateTime);
    };
    $("[data-add]", rep)?.addEventListener("click", () => {
      if ($$("[data-row]", body).length >= max) { alert("Maximum " + max + " rows."); return; }
      const frag = tpl.content.cloneNode(true);
      const row = frag.querySelector("[data-row]");
      body.appendChild(frag);
      wire(row); renumber();
      row.querySelector("input,select")?.focus();
    });
    body.addEventListener("click", e => {
      const btn = e.target.closest("[data-remove]");
      if (!btn) return;
      const rows = $$("[data-row]", body);
      if (rows.length <= (+rep.dataset.min || 0)) return;
      btn.closest("[data-row]").remove(); renumber();
    });
    renumber();
  });

  // Show/hide parts of a row from a select: <select data-switch="scope-selector"> + [data-when="value"] in the scope.
  function applySwitch(sel) {
    const scope = sel.closest(sel.dataset.switch) || document;
    const run = () => $$("[data-when]", scope).forEach(el => {
      if (el.closest(sel.dataset.switch) !== scope && scope !== document) return;
      const show = el.dataset.when.split(",").includes(sel.value);
      el.hidden = !show;  // hide only: rows post parallel arrays, disabled fields would shift them
    });
    if (!sel.dataset.switchWired) { sel.addEventListener("change", run); sel.dataset.switchWired = 1; }
    run();
  }
  $$("[data-switch]").forEach(applySwitch);

  // Yes/no blocks: reveal the note when Yes is chosen.
  $$("[data-need]").forEach(block => {
    const run = () => { const yes = $("input[value='1']", block).checked; $$("[data-if-yes]", block).forEach(el => el.hidden = !yes); };
    $$("input[type=radio]", block).forEach(r => r.addEventListener("change", run));
    run();
  });

  // Interactive Date & Time picker for datetime-local inputs:
  // clicking a minute (right time column) immediately commits value & closes popover.
  const MONTHS = ["January", "February", "March", "April", "May", "June",
                  "July", "August", "September", "October", "November", "December"];
  const DOW = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"];
  const p2 = n => String(n).padStart(2, "0");

  function parseDtl(val) {
    const m = String(val || "").trim().match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
    if (!m) return null;
    const y = +m[1], mo = +m[2] - 1, d = +m[3], hh = +m[4], mm = +m[5];
    if (mo < 0 || mo > 11 || d < 1 || d > 31 || hh > 23 || mm > 59) return null;
    return { y, mo, d, hh, mm, dateStr: `${m[1]}-${m[2]}-${m[3]}` };
  }

  function fmtDtl(y, mo, d, hh, mm) {
    return `${y}-${p2(mo + 1)}-${p2(d)}T${p2(hh)}:${p2(mm)}`;
  }

  let dtpPop = null, activeDtpInput = null, dtpState = null;

  function ensureDtpPop() {
    if (dtpPop) return dtpPop;
    dtpPop = document.createElement("div");
    dtpPop.className = "dtp-pop";
    dtpPop.setAttribute("role", "dialog");
    dtpPop.setAttribute("aria-label", "Date and time picker");
    dtpPop.hidden = true;
    dtpPop.innerHTML =
      `<div class="dtp-cal">` +
        `<div class="dtp-head">` +
          `<div class="dtp-ym"><select data-dtp-month aria-label="Month"></select><select data-dtp-year aria-label="Year"></select></div>` +
          `<div class="dtp-nav"><button type="button" data-dtp-prev aria-label="Previous month">&#9650;</button>` +
          `<button type="button" data-dtp-next aria-label="Next month">&#9660;</button></div>` +
        `</div>` +
        `<div class="dtp-dow">${DOW.map(d => `<span>${d}</span>`).join("")}</div>` +
        `<div class="dtp-days" data-dtp-days></div>` +
        `<div class="dtp-foot">` +
          `<button type="button" data-dtp-clear>Clear</button>` +
          `<div style="display:flex;gap:4px"><button type="button" data-dtp-today>Today</button><button type="button" data-dtp-done>Done</button></div>` +
        `</div>` +
      `</div>` +
      `<div class="dtp-time">` +
        `<div class="dtp-col" data-dtp-hours><div class="dtp-col-hdr">Hr</div></div>` +
        `<div class="dtp-col" data-dtp-mins><div class="dtp-col-hdr">Min</div></div>` +
      `</div>`;
    document.body.appendChild(dtpPop);

    const monthSel = $("[data-dtp-month]", dtpPop);
    monthSel.innerHTML = MONTHS.map((name, i) => `<option value="${i}">${name}</option>`).join("");
    const yearSel = $("[data-dtp-year]", dtpPop);
    const curY = new Date().getFullYear();
    const years = [];
    for (let y = curY - 5; y <= curY + 10; y++) years.push(`<option value="${y}">${y}</option>`);
    yearSel.innerHTML = years.join("");

    const hoursCol = $("[data-dtp-hours]", dtpPop);
    for (let h = 0; h < 24; h++) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "dtp-opt"; b.dataset.dtpHour = h; b.textContent = p2(h);
      hoursCol.appendChild(b);
    }
    const minsCol = $("[data-dtp-mins]", dtpPop);
    for (let m = 0; m < 60; m++) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "dtp-opt"; b.dataset.dtpMin = m; b.textContent = p2(m);
      minsCol.appendChild(b);
    }

    monthSel.addEventListener("change", () => {
      if (!dtpState) return;
      dtpState.viewMonth = +monthSel.value;
      renderDtp();
    });
    yearSel.addEventListener("change", () => {
      if (!dtpState) return;
      dtpState.viewYear = +yearSel.value;
      renderDtp();
    });
    $("[data-dtp-prev]", dtpPop).addEventListener("click", () => {
      if (!dtpState) return;
      dtpState.viewMonth -= 1;
      if (dtpState.viewMonth < 0) { dtpState.viewMonth = 11; dtpState.viewYear -= 1; }
      renderDtp();
    });
    $("[data-dtp-next]", dtpPop).addEventListener("click", () => {
      if (!dtpState) return;
      dtpState.viewMonth += 1;
      if (dtpState.viewMonth > 11) { dtpState.viewMonth = 0; dtpState.viewYear += 1; }
      renderDtp();
    });
    $("[data-dtp-clear]", dtpPop).addEventListener("click", () => {
      if (activeDtpInput) {
        activeDtpInput.value = "";
        activeDtpInput.dispatchEvent(new Event("input", { bubbles: true }));
        activeDtpInput.dispatchEvent(new Event("change", { bubbles: true }));
      }
      closeDtp();
    });
    $("[data-dtp-today]", dtpPop).addEventListener("click", () => {
      if (!activeDtpInput || !dtpState) return;
      const now = new Date();
      dtpState.y = now.getFullYear();
      dtpState.mo = now.getMonth();
      dtpState.d = now.getDate();
      dtpState.hh = now.getHours();
      dtpState.mm = now.getMinutes();
      clampDtpState(activeDtpInput, dtpState);
      dtpState.viewYear = dtpState.y;
      dtpState.viewMonth = dtpState.mo;
      commitDtp(activeDtpInput, dtpState);
      renderDtp(true);
    });
    $("[data-dtp-done]", dtpPop).addEventListener("click", () => {
      if (activeDtpInput && dtpState) commitDtp(activeDtpInput, dtpState);
      closeDtp();
    });

    dtpPop.addEventListener("click", e => {
      if (!activeDtpInput || !dtpState) return;
      const dayBtn = e.target.closest("[data-dtp-date]");
      if (dayBtn && !dayBtn.disabled) {
        const parts = dayBtn.dataset.dtpDate.split("-");
        dtpState.y = +parts[0]; dtpState.mo = +parts[1] - 1; dtpState.d = +parts[2];
        dtpState.viewYear = dtpState.y; dtpState.viewMonth = dtpState.mo;
        clampDtpState(activeDtpInput, dtpState);
        commitDtp(activeDtpInput, dtpState);
        renderDtp(false);
        return;
      }
      const hrBtn = e.target.closest("[data-dtp-hour]");
      if (hrBtn && !hrBtn.disabled) {
        dtpState.hh = +hrBtn.dataset.dtpHour;
        clampDtpState(activeDtpInput, dtpState);
        commitDtp(activeDtpInput, dtpState);
        renderDtp(false);
        return;
      }
      const minBtn = e.target.closest("[data-dtp-min]");
      if (minBtn && !minBtn.disabled) {
        dtpState.mm = +minBtn.dataset.dtpMin;
        clampDtpState(activeDtpInput, dtpState);
        commitDtp(activeDtpInput, dtpState);
        closeDtp();
      }
    });
    return dtpPop;
  }

  function clampDtpState(inp, st) {
    let val = fmtDtl(st.y, st.mo, st.d, st.hh, st.mm);
    const minP = parseDtl(inp.min);
    if (minP && val < fmtDtl(minP.y, minP.mo, minP.d, minP.hh, minP.mm)) {
      Object.assign(st, { y: minP.y, mo: minP.mo, d: minP.d, hh: minP.hh, mm: minP.mm });
      val = fmtDtl(st.y, st.mo, st.d, st.hh, st.mm);
    }
    const maxP = parseDtl(inp.max);
    if (maxP && val > fmtDtl(maxP.y, maxP.mo, maxP.d, maxP.hh, maxP.mm)) {
      Object.assign(st, { y: maxP.y, mo: maxP.mo, d: maxP.d, hh: maxP.hh, mm: maxP.mm });
    }
  }

  function commitDtp(inp, st) {
    const nextVal = fmtDtl(st.y, st.mo, st.d, st.hh, st.mm);
    inp.value = nextVal;
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function renderDtp(scrollTime) {
    if (!dtpPop || !dtpState || !activeDtpInput) return;
    const minP = parseDtl(activeDtpInput.min);
    const maxP = parseDtl(activeDtpInput.max);
    const selStr = `${dtpState.y}-${p2(dtpState.mo + 1)}-${p2(dtpState.d)}`;
    const now = new Date();
    const todayStr = `${now.getFullYear()}-${p2(now.getMonth() + 1)}-${p2(now.getDate())}`;

    $("[data-dtp-month]", dtpPop).value = dtpState.viewMonth;
    const yrSel = $("[data-dtp-year]", dtpPop);
    if (![...yrSel.options].some(o => +o.value === dtpState.viewYear)) {
      const opt = document.createElement("option");
      opt.value = dtpState.viewYear; opt.textContent = dtpState.viewYear;
      yrSel.appendChild(opt);
    }
    yrSel.value = dtpState.viewYear;

    const daysEl = $("[data-dtp-days]", dtpPop);
    const firstDow = new Date(dtpState.viewYear, dtpState.viewMonth, 1).getDay();
    const startDate = new Date(dtpState.viewYear, dtpState.viewMonth, 1 - firstDow);
    let html = "";
    for (let i = 0; i < 42; i++) {
      const dtObj = new Date(startDate.getFullYear(), startDate.getMonth(), startDate.getDate() + i);
      const y = dtObj.getFullYear(), mo = dtObj.getMonth(), d = dtObj.getDate();
      const dStr = `${y}-${p2(mo + 1)}-${p2(d)}`;
      const cls = ["dtp-day"];
      if (mo !== dtpState.viewMonth) cls.push("out");
      if (dStr === todayStr) cls.push("today");
      if (dStr === selStr) cls.push("on");
      const dis = (minP && dStr < minP.dateStr) || (maxP && dStr > maxP.dateStr);
      html += `<button type="button" class="${cls.join(" ")}" data-dtp-date="${dStr}"${dis ? " disabled" : ""}>${d}</button>`;
    }
    daysEl.innerHTML = html;

    const hoursCol = $("[data-dtp-hours]", dtpPop);
    const minsCol = $("[data-dtp-mins]", dtpPop);
    $$("[data-dtp-hour]", hoursCol).forEach(b => {
      const h = +b.dataset.dtpHour;
      b.classList.toggle("on", h === dtpState.hh);
      const dis = (minP && selStr === minP.dateStr && h < minP.hh) || (maxP && selStr === maxP.dateStr && h > maxP.hh);
      b.disabled = !!dis;
    });
    $$("[data-dtp-min]", minsCol).forEach(b => {
      const m = +b.dataset.dtpMin;
      b.classList.toggle("on", m === dtpState.mm);
      const dis = (minP && selStr === minP.dateStr && dtpState.hh === minP.hh && m < minP.mm) ||
                  (maxP && selStr === maxP.dateStr && dtpState.hh === maxP.hh && m > maxP.mm);
      b.disabled = !!dis;
    });

    if (scrollTime) {
      const hOn = $(".dtp-opt.on", hoursCol);
      const mOn = $(".dtp-opt.on", minsCol);
      if (hOn) hoursCol.scrollTop = Math.max(0, hOn.offsetTop - hoursCol.clientHeight / 2 + hOn.offsetHeight / 2);
      if (mOn) minsCol.scrollTop = Math.max(0, mOn.offsetTop - minsCol.clientHeight / 2 + mOn.offsetHeight / 2);
    }
  }

  function positionDtp(inp) {
    if (!dtpPop) return;
    const rect = inp.getBoundingClientRect();
    const popW = dtpPop.offsetWidth || 335;
    const popH = dtpPop.offsetHeight || 256;
    let top = rect.bottom + 4;
    if (top + popH > window.innerHeight - 8) {
      top = Math.max(8, rect.top - popH - 4);
    }
    let left = rect.left;
    if (left + popW > window.innerWidth - 8) {
      left = Math.max(8, window.innerWidth - popW - 8);
    }
    dtpPop.style.top = `${top}px`;
    dtpPop.style.left = `${left}px`;
  }

  function openDtp(inp) {
    if (inp.readOnly || inp.disabled) return;
    if (activeDtpInput === inp && dtpPop && !dtpPop.hidden) { closeDtp(); return; }
    ensureDtpPop();
    activeDtpInput = inp;
    const parsed = parseDtl(inp.value);
    const minP = parseDtl(inp.min);
    const now = new Date();
    const base = parsed || minP || { y: now.getFullYear(), mo: now.getMonth(), d: now.getDate(), hh: now.getHours(), mm: now.getMinutes() };
    dtpState = { y: base.y, mo: base.mo, d: base.d, hh: base.hh, mm: base.mm, viewYear: base.y, viewMonth: base.mo };
    clampDtpState(inp, dtpState);
    dtpState.viewYear = dtpState.y; dtpState.viewMonth = dtpState.mo;
    dtpPop.hidden = false;
    renderDtp(true);
    positionDtp(inp);
  }

  function closeDtp() {
    if (dtpPop) dtpPop.hidden = true;
    activeDtpInput = null;
    dtpState = null;
  }

  function wireDateTime(inp) {
    if (!inp || inp.dataset.dtpWired || inp.readOnly || inp.disabled) return;
    if (inp.closest(".dtp-wrap")) { inp.dataset.dtpWired = 1; return; }
    inp.dataset.dtpWired = 1;
    const wrap = document.createElement("span");
    wrap.className = "dtp-wrap";
    if (inp.style.marginTop) { wrap.style.marginTop = inp.style.marginTop; inp.style.marginTop = ""; }
    inp.parentNode.insertBefore(wrap, inp);
    wrap.appendChild(inp);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "dtp-btn";
    btn.tabIndex = -1;
    btn.setAttribute("aria-label", "Choose date and time");
    btn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>`;
    wrap.appendChild(btn);
  }

  $$("input[type='datetime-local']").forEach(wireDateTime);

  // Custom time picker for <input type="time">: commits and closes when minute is clicked.
  let tpPop = null, activeTpInput = null, tpState = null;

  function parseTp(val) {
    const m = /^(\d{2}):(\d{2})/.exec(val || "");
    if (!m) return null;
    const hh = +m[1], mm = +m[2];
    if (hh < 0 || hh > 23 || mm < 0 || mm > 59) return null;
    return { hh, mm };
  }

  function fmtTp(hh, mm) {
    return `${p2(hh)}:${p2(mm)}`;
  }

  function clampTpState(inp, st) {
    const val = fmtTp(st.hh, st.mm);
    const minP = parseTp(inp.min);
    if (minP && val < fmtTp(minP.hh, minP.mm)) {
      st.hh = minP.hh; st.mm = minP.mm;
    }
    const maxP = parseTp(inp.max);
    if (maxP && fmtTp(st.hh, st.mm) > fmtTp(maxP.hh, maxP.mm)) {
      st.hh = maxP.hh; st.mm = maxP.mm;
    }
  }

  function commitTp(inp, st) {
    inp.value = fmtTp(st.hh, st.mm);
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function ensureTpPop() {
    if (tpPop) return tpPop;
    tpPop = document.createElement("div");
    tpPop.className = "dtp-pop dtp-pop-time";
    tpPop.setAttribute("role", "dialog");
    tpPop.setAttribute("aria-label", "Time picker");
    tpPop.hidden = true;
    tpPop.innerHTML =
      `<div class="dtp-time" style="height:220px">` +
        `<div class="dtp-col" data-tp-hours><div class="dtp-col-hdr">Hr</div></div>` +
        `<div class="dtp-col" data-tp-mins><div class="dtp-col-hdr">Min</div></div>` +
      `</div>` +
      `<div class="dtp-foot">` +
        `<button type="button" data-tp-clear>Clear</button>` +
        `<div style="display:flex;gap:4px"><button type="button" data-tp-now>Now</button><button type="button" data-tp-done>Done</button></div>` +
      `</div>`;
    document.body.appendChild(tpPop);

    const hoursCol = $("[data-tp-hours]", tpPop);
    for (let h = 0; h < 24; h++) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "dtp-opt"; b.dataset.tpHour = h; b.textContent = p2(h);
      hoursCol.appendChild(b);
    }
    const minsCol = $("[data-tp-mins]", tpPop);
    for (let m = 0; m < 60; m++) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "dtp-opt"; b.dataset.tpMin = m; b.textContent = p2(m);
      minsCol.appendChild(b);
    }

    $("[data-tp-clear]", tpPop).addEventListener("click", () => {
      if (activeTpInput) {
        activeTpInput.value = "";
        activeTpInput.dispatchEvent(new Event("input", { bubbles: true }));
        activeTpInput.dispatchEvent(new Event("change", { bubbles: true }));
      }
      closeTp();
    });
    $("[data-tp-now]", tpPop).addEventListener("click", () => {
      if (!activeTpInput || !tpState) return;
      const now = new Date();
      tpState.hh = now.getHours();
      tpState.mm = now.getMinutes();
      clampTpState(activeTpInput, tpState);
      commitTp(activeTpInput, tpState);
      renderTp(true);
    });
    $("[data-tp-done]", tpPop).addEventListener("click", () => {
      if (activeTpInput && tpState) commitTp(activeTpInput, tpState);
      closeTp();
    });

    tpPop.addEventListener("click", e => {
      if (!activeTpInput || !tpState) return;
      const hrBtn = e.target.closest("[data-tp-hour]");
      if (hrBtn && !hrBtn.disabled) {
        tpState.hh = +hrBtn.dataset.tpHour;
        clampTpState(activeTpInput, tpState);
        commitTp(activeTpInput, tpState);
        renderTp(false);
        return;
      }
      const minBtn = e.target.closest("[data-tp-min]");
      if (minBtn && !minBtn.disabled) {
        tpState.mm = +minBtn.dataset.tpMin;
        clampTpState(activeTpInput, tpState);
        commitTp(activeTpInput, tpState);
        closeTp();
      }
    });
    return tpPop;
  }

  function renderTp(scrollTime) {
    if (!tpPop || !tpState || !activeTpInput) return;
    const minP = parseTp(activeTpInput.min);
    const maxP = parseTp(activeTpInput.max);
    const hoursCol = $("[data-tp-hours]", tpPop);
    const minsCol = $("[data-tp-mins]", tpPop);
    $$("[data-tp-hour]", hoursCol).forEach(b => {
      const h = +b.dataset.tpHour;
      b.classList.toggle("on", h === tpState.hh);
      const dis = (minP && h < minP.hh) || (maxP && h > maxP.hh);
      b.disabled = !!dis;
    });
    $$("[data-tp-min]", minsCol).forEach(b => {
      const m = +b.dataset.tpMin;
      b.classList.toggle("on", m === tpState.mm);
      const dis = (minP && tpState.hh === minP.hh && m < minP.mm) || (maxP && tpState.hh === maxP.hh && m > maxP.mm);
      b.disabled = !!dis;
    });
    if (scrollTime) {
      const hOn = $(".dtp-opt.on", hoursCol);
      const mOn = $(".dtp-opt.on", minsCol);
      if (hOn) hoursCol.scrollTop = Math.max(0, hOn.offsetTop - hoursCol.clientHeight / 2 + hOn.offsetHeight / 2);
      if (mOn) minsCol.scrollTop = Math.max(0, mOn.offsetTop - minsCol.clientHeight / 2 + mOn.offsetHeight / 2);
    }
  }

  function positionTp(inp) {
    if (!tpPop) return;
    const rect = inp.getBoundingClientRect();
    const popW = tpPop.offsetWidth || 120;
    const popH = tpPop.offsetHeight || 256;
    let top = rect.bottom + 4;
    if (top + popH > window.innerHeight - 8) top = Math.max(8, rect.top - popH - 4);
    let left = rect.left;
    if (left + popW > window.innerWidth - 8) left = Math.max(8, window.innerWidth - popW - 8);
    tpPop.style.top = `${top}px`;
    tpPop.style.left = `${left}px`;
  }

  function openTp(inp) {
    if (inp.readOnly || inp.disabled) return;
    if (activeTpInput === inp && tpPop && !tpPop.hidden) { closeTp(); return; }
    closeDtp();
    ensureTpPop();
    activeTpInput = inp;
    const parsed = parseTp(inp.value);
    const minP = parseTp(inp.min);
    const now = new Date();
    const base = parsed || minP || { hh: now.getHours(), mm: now.getMinutes() };
    tpState = { hh: base.hh, mm: base.mm };
    clampTpState(inp, tpState);
    tpPop.hidden = false;
    renderTp(true);
    positionTp(inp);
  }

  function closeTp() {
    if (tpPop) tpPop.hidden = true;
    activeTpInput = null;
    tpState = null;
  }

  function wireTime(inp) {
    if (!inp || inp.dataset.tpWired || inp.readOnly || inp.disabled) return;
    if (inp.closest(".dtp-wrap")) { inp.dataset.tpWired = 1; return; }
    inp.dataset.tpWired = 1;
    const wrap = document.createElement("span");
    wrap.className = "dtp-wrap";
    if (inp.style.marginTop) { wrap.style.marginTop = inp.style.marginTop; inp.style.marginTop = ""; }
    inp.parentNode.insertBefore(wrap, inp);
    wrap.appendChild(inp);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "dtp-btn";
    btn.dataset.tpBtn = "1";
    btn.tabIndex = -1;
    btn.setAttribute("aria-label", "Choose time");
    btn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>`;
    wrap.appendChild(btn);
  }

  $$("input[type='time']").forEach(wireTime);

  document.addEventListener("click", e => {
    const tpBtn = e.target.closest("[data-tp-btn]");
    if (tpBtn) {
      e.preventDefault();
      e.stopPropagation();
      const inp = tpBtn.closest(".dtp-wrap")?.querySelector("input[type='time']");
      if (inp) openTp(inp);
      return;
    }
    const btn = e.target.closest(".dtp-btn");
    if (btn) {
      e.preventDefault();
      e.stopPropagation();
      closeTp();
      const inp = btn.closest(".dtp-wrap")?.querySelector("input[type='datetime-local']");
      if (inp) openDtp(inp);
      return;
    }
    if (dtpPop && !dtpPop.hidden && !e.target.closest(".dtp-pop")) {
      closeDtp();
    }
    if (tpPop && !tpPop.hidden && !e.target.closest(".dtp-pop")) {
      closeTp();
    }
  });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      if (dtpPop && !dtpPop.hidden) closeDtp();
      if (tpPop && !tpPop.hidden) closeTp();
    }
  });
  window.addEventListener("resize", () => {
    if (activeDtpInput && dtpPop && !dtpPop.hidden) positionDtp(activeDtpInput);
    if (activeTpInput && tpPop && !tpPop.hidden) positionTp(activeTpInput);
  });

  if (typeof MutationObserver !== "undefined" && document.body) {
    new MutationObserver(muts => {
      for (const m of muts) {
        m.addedNodes.forEach(n => {
          if (n.nodeType !== 1) return;
          if (n.matches && n.matches("input[type='datetime-local']")) wireDateTime(n);
          else if (n.matches && n.matches("input[type='time']")) wireTime(n);
          else if (n.querySelectorAll) {
            $$("input[type='datetime-local']", n).forEach(wireDateTime);
            $$("input[type='time']", n).forEach(wireTime);
          }
        });
      }
    }).observe(document.body, { childList: true, subtree: true });
  }
})();
