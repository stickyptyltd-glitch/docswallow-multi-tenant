const model = { docs: [], collections: [], selected: null, passageSource: null, view: "all" };
const $ = s => document.querySelector(s);
const esc = x => String(x).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
const label = s => s === "ready" ? "Source checked" : s === "partial" ? "Partial coverage" : "Needs review";
const klass = s => s === "ready" ? "ready" : s === "partial" ? "partial" : "review";

function initTheme() {
  const html = document.documentElement;
  const toggle = $("#themeToggle");
  const icon = $("#themeIcon");
  const saved = localStorage.getItem("theme");
  const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  
  html.setAttribute("data-theme", theme);
  icon.textContent = theme === "dark" ? "☀" : "◑";
  
  if (toggle) {
    toggle.onclick = () => {
      const next = html.getAttribute("data-theme") === "dark" ? "light" : "dark";
      html.setAttribute("data-theme", next);
      localStorage.setItem("theme", next);
      icon.textContent = next === "dark" ? "☀" : "◑";
    };
  }
  
  document.addEventListener("keydown", e => {
    if (e.ctrlKey && e.shiftKey && e.key === "D") {
      e.preventDefault();
      toggle?.click();
    }
  });
}

function initShortcuts() {
  document.addEventListener("keydown", e => {
    if (e.target.matches("input, textarea, select")) return;
    
    switch (e.key) {
      case "/":
        e.preventDefault();
        $("#searchInput")?.focus();
        break;
      case "j":
      case "ArrowDown":
        e.preventDefault();
        focusNextRow(1);
        break;
      case "k":
      case "ArrowUp":
        e.preventDefault();
        focusNextRow(-1);
        break;
      case "Enter":
        if (model.selected) {
          e.preventDefault();
          $("#detailCard")?.scrollIntoView({block: "start"});
        }
        break;
      case "Escape":
        if (model.selected) {
          model.selected = null;
          render();
        }
        const dialog = document.querySelector("dialog[open]");
        dialog?.close();
        break;
    }
  });
}

function focusNextRow(dir) {
  const rows = Array.from(document.querySelectorAll(".doc-row:not([hidden])"));
  if (!rows.length) return;
  const current = model.selected ? rows.findIndex(r => r.dataset.id === model.selected) : -1;
  const next = Math.max(0, Math.min(rows.length - 1, current + dir));
  if (next >= 0) {
    model.selected = rows[next].dataset.id;
    render();
    rows[next].scrollIntoView({block: "nearest"});
  }
}

function initColumnResize() {
  const table = document.querySelector(".doc-table");
  if (!table) return;
  
  document.querySelectorAll(".doc-table th").forEach((th, i) => {
    if (th.querySelector(".resize-handle")) return;
    const handle = document.createElement("div");
    handle.className = "resize-handle";
    handle.style.cssText = "position:absolute;right:0;top:0;bottom:0;width:6px;cursor:col-resize;user-select:none;";
    th.style.position = "relative";
    th.appendChild(handle);
    
    let startX, startWidth;
    handle.addEventListener("mousedown", e => {
      e.preventDefault();
      startX = e.clientX;
      startWidth = th.offsetWidth;
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
      const move = e => {
        const newWidth = Math.max(80, startWidth + (e.clientX - startX));
        th.style.width = newWidth + "px";
        th.style.minWidth = newWidth + "px";
      };
      const up = () => {
        document.removeEventListener("mousemove", move);
        document.removeEventListener("mouseup", up);
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      };
      document.addEventListener("mousemove", move);
      document.addEventListener("mouseup", up);
    });
  });
}

initTheme();
initShortcuts();

async function api(url, options) {
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || "Local service error.");
    error.status = response.status;
    throw error;
  }
  return data;
}
function toast(message) {
  const box = $("#toast"); box.textContent = message; box.classList.add("show");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => box.classList.remove("show"), 4200);
}
let refreshVersion = 0;
let currentPage = 1;
let totalPages = 1;
async function refresh() {
  const version = ++refreshVersion;
  const params = new URLSearchParams({
    q: $("#searchInput").value.trim(),
    collection: $("#collectionFilter").value,
    status: $("#statusFilter").value,
    extension: $("#extensionFilter").value,
    year_from: $("#yearFrom").value,
    year_to: $("#yearTo").value,
    page: currentPage,
    per_page: $("#pageSize").value
  });
  const [collections, docs] = await Promise.all([api("/api/collections"), api("/api/documents?" + params.toString())]);
  if (version !== refreshVersion) return;
  if (docs.results !== undefined) {
    // Paginated response
    model.docs = docs.results;
    currentPage = docs.page;
    totalPages = docs.pages;
    updatePagination();
  } else {
    // Legacy response (array)
    model.docs = docs;
    currentPage = 1;
    totalPages = 1;
    updatePagination();
  }
  model.collections = collections;
  fillCollectionSelects();
  render();
}
function updatePagination() {
  const pageInfo = $("#pageInfo");
  const pagePrev = $("#pagePrev");
  const pageNext = $("#pageNext");
  if (totalPages <= 1) {
    $("#docPagination").classList.add("hidden");
  } else {
    $("#docPagination").classList.remove("hidden");
    pageInfo.textContent = `Page ${currentPage} of ${totalPages}`;
    pagePrev.disabled = currentPage <= 1;
    pageNext.disabled = currentPage >= totalPages;
  }
}
function fillCollectionSelects() {
  const filter = $("#collectionFilter"), oldValue = filter.value || "all";
  filter.innerHTML = '<option value="all">All collections</option>' + model.collections.map(c => '<option value="' + esc(c.name) + '">' + esc(c.name) + '</option>').join("");
  if (model.collections.some(c => c.name === oldValue)) filter.value = oldValue;
  const passageCollection = $("#passageCollection");
  const selectedPassageCollection = passageCollection.value;
  passageCollection.innerHTML = '<option value="">All collections</option>' + model.collections.map(c =>
    '<option value="' + esc(c.name) + '">' + esc(c.name) + '</option>').join("");
  if (model.collections.some(c => c.name === selectedPassageCollection)) passageCollection.value = selectedPassageCollection;
  const uploadCollection = $("#uploadCollection").value;
  $("#uploadCollection").innerHTML = model.collections.map(c => '<option value="' + esc(c.name) + '">' + esc(c.name) + '</option>').join("");
  if (model.collections.some(c => c.name === uploadCollection)) $("#uploadCollection").value = uploadCollection;
  updateInboxControls();
}
function filtered() {
  // Search is already applied server-side to the full extracted text. Do not
  // re-filter here against the short preview excerpt, which can hide valid hits.
  const collection = $("#collectionFilter").value, status = $("#statusFilter").value;
  return model.docs.filter(d => {
    if (model.view === "review" && d.state === "ready") return false;
    if (collection !== "all" && d.collection !== collection) return false;
    if (status === "review" && d.state === "ready") return false;
    if (["ready", "partial"].includes(status) && d.state !== status) return false;
    return true;
  });
}
function matchLabel(d) {
  if (!d.matches) return "";
  const citation = d.matches.length ? d.matches.map(match => match.citation).join(", ") : d.citation;
  return '<div class="doc-meta">' + esc(citation) + '</div>';
}
let selectedCollection = null;

function render() {
  const result = filtered(), pending = model.docs.filter(d => d.state !== "ready"), gaps = model.docs.filter(d => d.state === "partial");
  $("#docRows").innerHTML = result.map(d => '<tr class="doc-row ' + (d.id === model.selected ? "selected" : "") + '" data-id="' + esc(d.id) + '"><td><button type="button" class="doc-name">' + esc(d.title) + '</button><div class="doc-meta">' + esc(d.file) + ' · ' + esc(d.kind) + '</div>' + matchLabel(d) + '</td><td><span class="collection-tag">' + esc(d.collection) + '</span></td><td><span class="status ' + klass(d.state) + '"><i class="status-dot"></i>' + label(d.state) + '</span></td><td>' + d.coverage + '%</td></tr>').join("");
  $("#emptyRows").classList.toggle("hidden", result.length > 0);
  $("#stat-docs").textContent = result.length;
  $("#stat-review").textContent = pending.length;
  $("#stat-gaps").textContent = gaps.length;
  $("#stat-collections").textContent = model.collections.length;
  $("#collectionSummary").innerHTML = model.collections.map((c,i) => '<div class="collection-row" data-collection="' + esc(c.name) + '"><span class="collection-name"><i class="collection-color" style="background:' + ["#64a991","#7097c5","#d2a15e","#8d78b5"][i%4] + '"></i>' + esc(c.name) + '</span><span class="collection-count">' + c.document_count + ' sources</span></div>').join("");
  
  // Add click handlers for collection rows to enable export
  document.querySelectorAll(".collection-row").forEach(row => {
    row.style.cursor = "pointer";
    row.onclick = () => {
      document.querySelectorAll(".collection-row").forEach(r => r.classList.remove("selected"));
      row.classList.add("selected");
      selectedCollection = row.dataset.collection;
      $("#collectionExport").classList.remove("hidden");
      updateExportButtons();
    };
  });
  
  document.querySelectorAll(".doc-row").forEach(row => row.addEventListener("click", async () => {
    model.selected = row.dataset.id;
    model.passageSource = null;
    document.querySelector(".doc-row.selected")?.classList.remove("selected");
    row.classList.add("selected");
    await renderDetail();
    if (window.matchMedia("(max-width: 900px)").matches && model.selected === row.dataset.id) {
      $("#detailCard").scrollIntoView({block:"start"});
    }
  }));
  initColumnResize();
  renderDetail();
}
function pdfOutcome(counts) {
  const parts = [counts.extracted + " of " + counts.total + " pages with extractable text"];
  if (counts.ocr_required.length) parts.push("OCR or manual review required on pages " + counts.ocr_required.join(", "));
  if (counts.failed.length) parts.push("Extraction failed on pages " + counts.failed.join(", "));
  return parts.join(" · ");
}
function sourcePassage(citation, text, label = "Source passage") {
  return '<div class="source-box"><div class="source-label">' + esc(label + " · " + citation) + '</div>' + esc(text) + '</div>';
}
function onlineProvenance(sources = []) {
  return sources.map(source =>
    '<div class="source-text"><strong>' + esc(source.source_title) + '</strong><br>' +
    '<a href="' + esc(source.source_url) + '" target="_blank" rel="noopener noreferrer">' +
    esc(source.repository + " · " + source.source_version) + '</a> · ' + esc(source.license) +
    '<br>' + esc(source.source_citation) + (source.doi ? '<br>DOI ' + esc(source.doi) : '') +
    '<br>Imported ' + esc(source.imported_at) + '</div>'
  ).join("");
}
function sourceDetails(d, summary) {
  if (!d.pages) {
    return sourcePassage(d.citation, d.excerpt) + '<details class="source-text"><summary>View captured text</summary><pre>' + esc(d.text) + '</pre></details>';
  }
  const matches = summary.matches;
  const passages = matches?.length
    ? matches.map(match => sourcePassage(match.citation, match.excerpt, "Search match")).join("")
    : d.excerpt ? sourcePassage(d.citation, d.excerpt) : "";
  const statusLabels = {EXTRACTED: "Text extracted", OCR_REQUIRED: "OCR or manual review required", FAILED: "Extraction failed"};
  return '<p class="detail-meta">' + esc(pdfOutcome(d.page_counts)) + '</p>' + passages +
    '<div class="source-text"><strong>Page extraction status</strong></div>' +
    d.pages.map(page => {
      const heading = "Page " + page.page_number + " · " + statusLabels[page.extraction_status];
      return page.extracted_text
        ? '<details class="source-text" data-source-page="' + page.page_number + '"><summary>' + esc(heading + " · " + page.char_count + " characters") + '</summary><pre>' + esc(page.extracted_text) + '</pre></details>'
        : '<div class="source-text" data-source-page="' + page.page_number + '"><strong>' + esc(heading) + '</strong><p>' + esc(page.note) + '</p>' +
          (page.ocr_text ? '<details><summary>View unverified OCR text</summary><pre>' + esc(page.ocr_text) + '</pre></details>' : '') +
          (page.ocr_note ? '<p>' + esc(page.ocr_note + " · " + page.ocr_engine + " · " + page.ocr_date) + '</p>' : '') +
          '<button class="secondary" data-ocr-page="' + page.page_number + '">' + (page.ocr_outcome ? "Retry OCR" : "Run local OCR") + '</button></div>';
    }).join("");
}

function updateExportButtons() {
  const enabled = selectedCollection && model.collections.some(c => c.name === selectedCollection && c.document_count > 0);
  $("#exportBibtex").disabled = !enabled;
  $("#exportRis").disabled = !enabled;
  $("#exportCsl").disabled = !enabled;
  $("#exportZip").disabled = !enabled;
}

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

async function exportCollection(format) {
  if (!selectedCollection) return;
  const btn = $("#export" + format.charAt(0).toUpperCase() + format.slice(1));
  btn.disabled = true;
  btn.textContent = "Exporting…";
  try {
    const response = await fetch("/api/collections/" + encodeURIComponent(selectedCollection) + "/export/" + format, {
      headers: { Accept: format === "zip" ? "application/zip" : "text/plain" }
    });
    if (!response.ok) throw new Error((await response.json()).error || "Export failed");
    const blob = await response.blob();
    const filename = selectedCollection.replace(/[^a-zA-Z0-9_-]/g, "_") + "." + (format === "zip" ? "zip" : format === "csl" ? "csl.json" : format);
    downloadBlob(blob, filename);
    toast("Exported " + format.toUpperCase());
  } catch (error) {
    toast(error.message);
  } finally {
    btn.disabled = false;
    btn.textContent = format.toUpperCase();
  }
}

$("#exportBibtex").onclick = () => exportCollection("bibtex");
$("#exportRis").onclick = () => exportCollection("ris");
$("#exportCsl").onclick = () => exportCollection("csl");
$("#exportZip").onclick = () => exportCollection("zip");

let detailVersion = 0;
async function renderDetail(passageSource) {
  const version = ++detailVersion;
  const card = $("#detailCard");
  const pinned = model.passageSource?.id === model.selected ? model.passageSource : null;
  const summary = pinned || model.docs.find(d => d.id === model.selected);
  if (!summary) {
    card.innerHTML = '<div class="card-head"><div><div class="card-title">Source details</div><div class="card-subtitle">Select a document to inspect its record.</div></div></div><div class="detail-empty"><div class="detail-icon">⌕</div>Select a source to see its status, coverage, and cited passage.</div>';
    return;
  }
  let d; try { d = await api("/api/documents/" + encodeURIComponent(summary.id)); } catch(e) { toast(e.message); return; }
  if (version !== detailVersion) return;
  card.innerHTML = '<div class="card-head"><div><div class="card-title">Source details</div><div class="card-subtitle">Original source and capture record</div></div><button class="secondary" id="closeDetail" aria-label="Close">×</button></div><div class="detail-body"><h2 class="detail-title">' + esc(d.title) + '</h2><div class="detail-meta">' + esc(d.file) + '<br>' + esc(d.kind) + ' · ' + esc(d.collection) + ' · ' + esc(d.date) + '</div><div class="detail-status"><span class="status ' + klass(d.state) + '"><i class="status-dot"></i>' + label(d.state) + '</span></div><div class="coverage"><div class="coverage-head"><span>' + (d.pages ? "Pages with text" : "Capture status") + '</span><span>' + d.coverage + '%</span></div><div class="bar"><i style="width:' + d.coverage + '%"></i></div><small>' + esc(d.coverageText) + '</small></div>' + onlineProvenance(d.online_sources) + sourceDetails(d, summary) + '<div class="review-actions"><button class="secondary" id="fidelityBtn">Mark source checked</button><button class="secondary" id="correctionBtn">Needs correction</button></div><div class="review-note">Source checks record fidelity. Clinical currency remains unassessed.</div>' +
    (d.synthetic ? "" : '<button class="secondary danger" type="button" id="removeDocumentBtn" style="margin-top:12px">Remove document</button>') + '</div>';
  $("#closeDetail").onclick = () => { model.selected = null; model.passageSource = null; render(); };
  $("#fidelityBtn").disabled = d.state === "partial";
  $("#fidelityBtn").onclick = () => sendReview(d.id,"source_checked");
  $("#correctionBtn").onclick = () => sendReview(d.id,"needs_correction");
  const remove = $("#removeDocumentBtn");
  if (remove) remove.onclick = () => openRemoval(d);
  card.querySelectorAll("[data-ocr-page]").forEach(button => {
    button.onclick = () => runOcr(d.id, button.dataset.ocrPage, button);
  });
  // PDF viewer
  if (d.extension === ".pdf" && d.pages) {
    $("#pdfViewer").classList.remove("hidden");
    initPdfViewer(d.id, d.pages.length);
  } else {
    $("#pdfViewer").classList.add("hidden");
  }
  if (passageSource) {
    const page = passageSource.page && card.querySelector('[data-source-page="' + passageSource.page + '"]');
    const text = page?.matches("details") ? page : (page || card).querySelector("details");
    if (text) text.open = true;
    (page || card).scrollIntoView({block:"center"});
  }
}
let removalTarget = null;
const removeDialog = $("#removeDocumentDialog");

function openRemoval(document) {
  removalTarget = document;
  $("#removeDocumentName").textContent = document.title;
  $("#removeDocumentStatus").textContent = "";
  removeDialog.showModal();
}

$("#cancelRemoveBtn").onclick = () => removeDialog.close();
removeDialog.addEventListener("cancel", event => {
  if ($("#confirmRemoveBtn").disabled) event.preventDefault();
});
$("#removeDocumentForm").onsubmit = async event => {
  event.preventDefault();
  const document = removalTarget;
  if (!document) return;
  const submit = $("#confirmRemoveBtn");
  const cancel = $("#cancelRemoveBtn");
  submit.disabled = true;
  cancel.disabled = true;
  $("#removeDocumentStatus").textContent = "Removing document…";
  try {
    const result = await api("/api/documents/" + encodeURIComponent(document.id), {method:"DELETE"});
    if (model.selected === document.id) model.selected = null;
    if (model.passageSource?.id === document.id) model.passageSource = null;
    passageVersion++;
    passageResults.querySelectorAll("[data-document]").forEach(entry => {
      if (entry.dataset.document === document.id) entry.remove();
    });
    passageStatus.textContent = "Library updated. Search again to refresh the ranking.";
    removeDialog.close();
    toast(result.warning || "Document removed.");
    await refresh();
  } catch (error) {
    if (removeDialog.open) $("#removeDocumentStatus").textContent = error.status === 405
      ? "Restart DocSwallow from this project folder before removing documents."
      : error.message;
    else toast(error.message);
  } finally {
    submit.disabled = false;
    cancel.disabled = false;
  }
};

async function runOcr(id, number, button) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Running OCR…";
  try {
    const result = await api("/api/documents/" + encodeURIComponent(id) + "/pages/" + number + "/ocr",
      {method:"POST"});
    toast("Page " + number + " · " + result.note);
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}
async function sendReview(id, decision) {
  try { await api("/api/documents/"+encodeURIComponent(id)+"/review", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({decision,rationale:"Prototype review action"})}); toast("Review decision saved locally."); await refresh(); }
  catch(e) { toast(e.message); }
}

let pdfState = { id: null, page: 1, totalPages: 0, scale: 1, pdfDoc: null };

async function initPdfViewer(documentId, totalPages) {
  if (pdfState.id === documentId && pdfState.pdfDoc) {
    // Already loaded, just show
    pdfState.totalPages = totalPages;
    updatePdfPageInfo();
    return;
  }
  
  pdfState = { id: documentId, page: 1, totalPages, scale: 1, pdfDoc: null };
  updatePdfPageInfo();
  
  const canvas = $("#pdfCanvas");
  const container = $("#pdfContainer");
  
  // Fetch first page to get dimensions
  try {
    const response = await fetch("/api/documents/" + encodeURIComponent(documentId) + "/original?page=1", {
      headers: { Range: "bytes=0-" }
    });
    if (!response.ok) throw new Error("Failed to load PDF");
    
    const blob = await response.blob();
    const arrayBuffer = await blob.arrayBuffer();
    
    // Load PDF.js from CDN if not available
    if (!window.pdfjsLib) {
      await loadPdfJs();
    }
    
    const loadingTask = window.pdfjsLib.getDocument({ data: arrayBuffer });
    pdfState.pdfDoc = await loadingTask.promise;
    renderPdfPage(1);
  } catch (error) {
    console.error("PDF load error:", error);
    container.innerHTML = '<div style="padding: 40px; text-align: center; color: var(--muted);">Unable to load PDF preview.<br><a href="/api/documents/' + encodeURIComponent(documentId) + '/original" class="secondary" style="margin-top: 12px; display: inline-block;">Download PDF instead</a></div>';
  }
}

function loadPdfJs() {
  return new Promise((resolve, reject) => {
    if (window.pdfjsLib) return resolve();
    const script = document.createElement("script");
    script.src = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.4.168/pdf.min.mjs";
    script.type = "module";
    script.onload = () => {
      // pdf.js ESM module sets pdfjsLib on window
      setTimeout(() => resolve(), 100);
    };
    script.onerror = reject;
    document.head.appendChild(script);
  });
}

async function renderPdfPage(pageNum) {
  if (!pdfState.pdfDoc) return;
  
  const canvas = $("#pdfCanvas");
  const container = $("#pdfContainer");
  const ctx = canvas.getContext("2d");
  
  const page = await pdfState.pdfDoc.getPage(pageNum);
  const viewport = page.getViewport({ scale: pdfState.scale });
  
  canvas.width = viewport.width;
  canvas.height = viewport.height;
  canvas.style.width = viewport.width + "px";
  canvas.style.height = viewport.height + "px";
  
  container.style.width = (viewport.width + 20) + "px";
  container.style.height = (viewport.height + 20) + "px";
  
  await page.render({ canvasContext: ctx, viewport }).promise;
  pdfState.page = pageNum;
  updatePdfPageInfo();
}

function updatePdfPageInfo() {
  $("#pdfPageInfo").textContent = `Page ${pdfState.page} of ${pdfState.totalPages}`;
  $("#pdfPrevPage").disabled = pdfState.page <= 1;
  $("#pdfNextPage").disabled = pdfState.page >= pdfState.totalPages;
  $("#pdfDownload").href = "/api/documents/" + encodeURIComponent(pdfState.id) + "/original";
}

$("#pdfPrevPage").onclick = () => { if (pdfState.page > 1) renderPdfPage(pdfState.page - 1); };
$("#pdfNextPage").onclick = () => { if (pdfState.page < pdfState.totalPages) renderPdfPage(pdfState.page + 1); };
$("#pdfZoom").onchange = () => {
  pdfState.scale = parseFloat($("#pdfZoom").value);
  renderPdfPage(pdfState.page);
};

$("#uploadBtn").onclick = () => $("#filePicker").click();

function handleFiles(files) {
  const fileArray = Array.from(files || []);
  if (!fileArray.length) return;
  const collection = $("#uploadCollection").value;
  const feedback = $("#uploadFeedback");
  const results = [];
  $("#uploadBtn").disabled = true;
  feedback.classList.remove("hidden");
  try {
    for (const file of fileArray) {
      const type = file.name.split(".").pop().toUpperCase();
      const name = file.name + " (" + type + ")";
      feedback.textContent = "Processing " + name + "…";
      const form = new FormData();
      form.append("file", file);
      form.append("collection", collection);
      try {
        const result = await api("/api/documents", {method:"POST", body:form});
        if (result.duplicate) {
          model.selected = result.document;
          results.push(name + " · Identical file already stored in this collection.");
        } else {
          const doc = result.document;
          model.selected = doc.id;
          const outcome = doc.state === "partial" ? "Stored with partial coverage" : "Stored locally";
          results.push(name + " · " + outcome + (doc.page_counts ? " · " + pdfOutcome(doc.page_counts) : "") + ".");
        }
      } catch (error) {
        results.push(name + " · " + error.message);
      }
    }
    feedback.replaceChildren(...results.map(message => {
      const line = document.createElement("div");
      line.textContent = message;
      return line;
    }));
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    $("#filePicker").value = "";
    $("#uploadBtn").disabled = false;
  }
}

$("#filePicker").onchange = async event => {
  handleFiles(event.target.files);
};

const dropZone = document.querySelector(".upload-actions");
["dragenter", "dragover", "dragleave", "drop"].forEach(evt => {
  dropZone.addEventListener(evt, e => {
    e.preventDefault();
    e.stopPropagation();
    if (evt === "dragenter" || evt === "dragover") {
      dropZone.classList.add("drag-over");
    } else {
      dropZone.classList.remove("drag-over");
    }
  });
});

dropZone.addEventListener("drop", e => {
  handleFiles(e.dataTransfer.files);
});
const inbox = {busy: false, limit: 10, truncated: false};
const inboxFiles = $("#inboxFiles");
const inboxStatus = $("#inboxStatus");
const inboxImportStatus = $("#inboxImportStatus");
const inboxImportResults = $("#inboxImportResults");

function updateInboxControls() {
  const boxes = Array.from(inboxFiles.querySelectorAll("input[type=checkbox]"));
  const selected = boxes.filter(box => box.checked).length;
  for (const box of boxes) box.disabled = inbox.busy || (!box.checked && selected >= inbox.limit);
  $("#scanInboxBtn").disabled = inbox.busy;
  $("#importInboxBtn").disabled = inbox.busy || selected === 0 || !$("#uploadCollection").value;
  if (!inbox.busy && boxes.length) {
    inboxStatus.textContent = selected + " of " + boxes.length + " selected · Up to " + inbox.limit + " per import." +
      (inbox.truncated ? " The inbox has more files than this scan can display." : "");
  }
}

function inboxFileRow(file) {
  const row = document.createElement("label");
  row.className = "online-result";
  const box = document.createElement("input");
  box.type = "checkbox";
  box.value = file.name;
  const name = document.createElement("span");
  name.className = "online-result-body";
  name.textContent = file.name;
  const size = document.createElement("span");
  size.className = "detail-meta";
  size.textContent = file.size < 1024 ? file.size + " B" : (file.size / 1024).toLocaleString(undefined, {maximumFractionDigits:1}) + " KiB";
  row.append(box, name, size);
  return row;
}

$("#uploadCollection").addEventListener("change", updateInboxControls);
inboxFiles.onchange = updateInboxControls;
$("#scanInboxBtn").onclick = async () => {
  inbox.busy = true;
  inboxStatus.textContent = "Scanning the inbox…";
  updateInboxControls();
  try {
    const data = await api("/api/inbox");
    inbox.limit = data.batch_limit;
    inbox.truncated = data.truncated;
    $("#inboxPath").textContent = data.path;
    inboxFiles.replaceChildren(...data.items.map(inboxFileRow));
    if (!data.items.length) {
      inboxStatus.textContent = data.truncated
        ? "No eligible files were found within the scan limit."
        : "No eligible files in the inbox. Add files to the folder above and scan again.";
    }
  } catch (error) {
    inboxFiles.replaceChildren();
    inboxStatus.textContent = error.status === 404
      ? "Restart DocSwallow from this project folder, then reload to use the inbox."
      : error.message;
  } finally {
    inbox.busy = false;
    updateInboxControls();
  }
};

$("#inboxForm").onsubmit = async event => {
  event.preventDefault();
  if (inbox.busy) return;
  const boxes = Array.from(inboxFiles.querySelectorAll("input:checked"));
  const collection = $("#uploadCollection").value;
  if (!boxes.length || !collection) return;
  inbox.busy = true;
  inboxImportStatus.textContent = "Importing " + boxes.length + " into " + collection + "…";
  inboxImportResults.replaceChildren();
  inboxImportResults.classList.add("hidden");
  updateInboxControls();
  try {
    const data = await api("/api/inbox/import", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({collection, names:boxes.map(box => box.value)})});
    const finished = new Set(data.results.filter(item => item.ok).map(item => item.name));
    boxes.forEach(box => { if (finished.has(box.value)) box.checked = false; });
    inboxImportResults.replaceChildren(...data.results.map(item => {
      const line = document.createElement("li");
      const outcome = item.ok
        ? (item.duplicate ? "Already stored in " + collection : "Imported into " + collection +
          (item.document.page_counts ? " · " + pdfOutcome(item.document.page_counts) : ""))
        : item.error;
      line.textContent = item.name + " · " + outcome;
      return line;
    }));
    inboxImportResults.classList.remove("hidden");
    const imported = data.results.filter(item => item.ok && !item.duplicate);
    const duplicates = finished.size - imported.length;
    inboxImportStatus.textContent = imported.length + " imported · " + duplicates + " already stored · " +
      (data.results.length - finished.size) + " failed.";
    if (imported.length) {
      model.selected = imported.at(-1).document.id;
      await refresh().catch(error => toast("Files were imported. Reload to refresh the library. " + error.message));
    }
  } catch (error) {
    inboxImportStatus.textContent = error.message;
  } finally {
    inbox.busy = false;
    updateInboxControls();
  }
};

const collectionDialog = $("#addCollectionDialog");
$("#newCollectionBtn").onclick = () => {
  $("#addCollectionForm").reset();
  $("#addCollectionStatus").textContent = "";
  collectionDialog.showModal();
};
$("#cancelCollectionBtn").onclick = () => collectionDialog.close();
collectionDialog.addEventListener("cancel", event => {
  if ($("#confirmCollectionBtn").disabled) event.preventDefault();
});
$("#addCollectionForm").onsubmit = async event => {
  event.preventDefault();
  const name = $("#newCollectionName").value.trim();
  const submit = $("#confirmCollectionBtn");
  const cancel = $("#cancelCollectionBtn");
  submit.disabled = true;
  cancel.disabled = true;
  $("#addCollectionStatus").textContent = "Creating collection…";
  try {
    const created = await api("/api/collections", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({name})});
    collectionDialog.close();
    toast("Collection created.");
    await refresh();
    $("#uploadCollection").value = created.name;
  } catch (error) {
    if (collectionDialog.open) $("#addCollectionStatus").textContent = error.message;
    else toast(error.message);
  } finally {
    submit.disabled = false;
    cancel.disabled = false;
  }
};
$("#searchInput").oninput = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#collectionFilter").onchange = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#statusFilter").onchange = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#extensionFilter").onchange = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#yearFrom").onchange = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#yearTo").onchange = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#pageSize").onchange = () => { currentPage = 1; refresh().catch(e => toast(e.message)); };
$("#pagePrev").onclick = () => { if (currentPage > 1) { currentPage--; refresh().catch(e => toast(e.message)); } };
$("#pageNext").onclick = () => { if (currentPage < totalPages) { currentPage++; refresh().catch(e => toast(e.message)); } };
const workspaceButtons = Array.from(document.querySelectorAll("[data-workspace]"));
function showWorkspace() {
  const route = location.hash.slice(1);
  const selected = workspaceButtons.some(button => button.dataset.workspace === route) ? route : "library";
  for (const button of workspaceButtons) {
    if (button.dataset.workspace === selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== selected;
}
for (const button of workspaceButtons) button.onclick = () => { location.hash = button.dataset.workspace; };
window.addEventListener("hashchange", showWorkspace);
showWorkspace();

const libraryButtons = Array.from(document.querySelectorAll(".library-views button"));
for (const button of libraryButtons) button.onclick = () => {
  model.view = button.dataset.view;
  for (const control of libraryButtons) control.setAttribute("aria-pressed", String(control === button));
  $("#tableTitle").textContent = model.view === "review" ? "Review queue" : "Documents";
  $("#tableSubtitle").textContent = model.view === "review" ? "Check source fidelity and inspect coverage gaps." : "Select a source to inspect its text and coverage.";
  render();
};
let passageVersion = 0;
const passageStatus = $("#passageStatus");
const passageResults = $("#passageResults");

function showPassage(result) {
  const entry = document.createElement("article");
  entry.className = "passage-card";
  entry.dataset.document = result.id;
  const version = result.source_versions.length ? result.source_versions.join(", ") : result.version;
  const score = result.score !== undefined ? Math.round((result.score || 0) * 100) : 0;
  entry.innerHTML = '<strong>' + esc(result.title) + '</strong>' +
    '<div class="detail-meta">' + esc([result.collection, result.citation, label(result.review_state), score + "% match"].join(" · ")) + '</div>' +
    '<blockquote class="source-box">' + esc(result.text) + '</blockquote>' +
    '<div class="detail-meta">' + esc(result.page_counts ? pdfOutcome(result.page_counts) : result.coverage_note) + '</div>' +
    '<div class="detail-meta">' + esc("Version " + version + " · Added " + result.created_at.slice(0, 10) +
      " · Clinical currency: " + result.clinical_currency.toLowerCase()) + '</div>';
  const open = document.createElement("button");
  open.className = "secondary";
  open.type = "button";
  open.textContent = "Open source details";
  open.onclick = () => {
    model.selected = result.id;
    model.passageSource = result;
    renderDetail(result);
  };
  entry.append(open);
  passageResults.append(entry);
}

$("#passageForm").onsubmit = async event => {
  event.preventDefault();
  const version = ++passageVersion;
  passageResults.replaceChildren();
  passageStatus.textContent = "Searching captured text…";
  const params = new URLSearchParams({
    q: $("#passageQuery").value.trim(),
    collection: $("#passageCollection").value,
    ocr: $("#passageOcr").checked ? "yes" : "no"
  });
  try {
    const result = await api("/api/passages?" + params);
    if (version !== passageVersion) return;
    if (!result.results.length) {
      passageStatus.textContent = params.get("ocr") === "yes"
        ? "No matching passages. Try fewer terms or a different collection. For a scanned page, run OCR from its source details first."
        : "No matching passages. Try fewer terms or a different collection. To search scanned text, select Include unverified OCR.";
      return;
    }
    passageStatus.textContent = (result.more ? "Showing the first " : "") + result.results.length +
      (result.results.length === 1 ? " matching passage." : " matching passages. Compare the wording and numbers across sources.");
    if (result.summary) {
      passageStatus.textContent += " " + result.summary;
    }
    result.results.forEach(showPassage);
  } catch (error) {
    if (version === passageVersion) {
      passageStatus.textContent = error.status === 404
        ? "The running server does not have passage search. Restart DocSwallow from this project folder, then reload."
        : error.message;
    }
  }
};
for (const control of ["#passageQuery", "#passageCollection", "#passageOcr"]) {
  $(control).oninput = () => {
    passageVersion++;
    passageResults.replaceChildren();
    passageStatus.textContent = "";
  };
}

const online = {request: null, cursor: null, version: 0, importing: false};
const onlineStatus = $("#onlineStatus");
const onlineImportStatus = $("#onlineImportStatus");
$("#onlineSource").onchange = () => {
  $("#literatureOptions").classList.toggle("hidden", $("#onlineSource").value !== "literature");
  online.version++;
  $("#onlineResults").replaceChildren();
  $("#onlineMore").classList.add("hidden");
  onlineStatus.textContent = "";
};

function showOnlineResult(record) {
  const row = document.createElement("div");
  row.className = "online-result";
  const body = document.createElement("div");
  body.className = "online-result-body";
  const title = document.createElement(record.url ? "a" : "strong");
  title.textContent = record.title;
  if (record.url) {
    title.href = record.url;
    title.target = "_blank";
    title.rel = "noopener noreferrer";
  }
  body.append(title);
  const meta = document.createElement("div");
  meta.className = "detail-meta";
  const availability = record.pmcid && !record.can_request_import ? "Source link only" : "";
  meta.textContent = [record.authors, record.publication, record.year, record.type,
    record.pmcid, record.license, availability].filter(Boolean).join(" · ");
  body.append(meta);
  row.append(body);
  if (record.can_request_import) {
    const actions = document.createElement("div");
    actions.className = "online-result-actions";
    for (const format of (record.has_pdf ? ["pdf", "txt"] : ["txt"])) {
      const button = document.createElement("button");
      button.className = "secondary";
      button.type = "button";
      button.textContent = "Import " + format.toUpperCase();
      button.disabled = online.importing;
      button.onclick = () => importArticle(record, format);
      actions.append(button);
    }
    row.append(actions);
  }
  $("#onlineResults").append(row);
}

async function findOnline(append) {
  const version = ++online.version;
  const request = online.request;
  const more = $("#onlineMore");
  more.classList.add("hidden");
  onlineStatus.textContent = "Searching online…";
  if (!append) $("#onlineResults").replaceChildren();
  try {
    const result = await api("/api/online/search", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(append ? {...request, cursor:online.cursor} : request)});
    if (version !== online.version) return;
    result.results.forEach(showOnlineResult);
    online.cursor = result.next;
    more.classList.toggle("hidden", online.cursor == null);
    const shown = $("#onlineResults").childElementCount;
    onlineStatus.textContent = shown
      ? shown + " shown · " + result.total.toLocaleString() + " catalogue matches"
      : "No results. Try a broader topic or adjust the filters.";
  } catch (error) {
    if (version !== online.version) return;
    onlineStatus.textContent = error.message;
    if (append) more.classList.remove("hidden");
  }
}

$("#onlineForm").onsubmit = event => {
  event.preventDefault();
  online.request = {source:$("#onlineSource").value, query:$("#onlineQuery").value.trim(),
    australia:$("#onlineAustralia").checked, open_access:$("#onlineOpen").checked, sort:$("#onlineSort").value};
  online.cursor = null;
  findOnline(false);
};
$("#onlineMore").onclick = () => findOnline(true);

async function importArticle(record, format) {
  if (online.importing) return;
  online.importing = true;
  for (const button of document.querySelectorAll(".online-result-actions button")) button.disabled = true;
  onlineImportStatus.textContent = "Checking archive licence and importing " + record.pmcid + "…";
  try {
    const result = await api("/api/online/import", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({pmcid:record.pmcid, format, collection:$("#uploadCollection").value})});
    model.selected = result.duplicate ? result.document : result.document.id;
    onlineImportStatus.textContent = result.duplicate ? "Identical file already exists. Online provenance recorded."
      : "Imported " + record.pmcid + " into " + result.document.collection +
        (result.document.page_counts ? " · " + pdfOutcome(result.document.page_counts) : "") + ".";
    $("#searchInput").value = "";
    $("#collectionFilter").value = "all";
    $("#statusFilter").value = "all";
    await refresh();
  } catch (error) {
    onlineImportStatus.textContent = error.message;
  } finally {
    online.importing = false;
    for (const button of document.querySelectorAll(".online-result-actions button")) button.disabled = false;
  }
}

refresh().catch(error => { toast("Start the app with python3 app.py, then reload."); console.error(error); });
