/* Agentic Software Factory Control Panel — Vanilla JS Client (Zero External Dependencies) */
(function () {
  "use strict";

  const stateStore = {
    context: null,
    runs: [],
    selectedChangeId: null,
    runDetail: null,
    selectedArtifactName: null,
    artifactCache: null,
    showRawArtifact: false,
    demoGuardrails: false,
    busy: false,
    busyTimerId: null,
    busyStartedAt: 0,
    lastRetryAction: null,
    triageDraftsByRun: {},
    stepOptions: {
      verifDeterministic: false,
      secDeterministic: false,
      evidDeterministic: false,
      fixRerunSecurity: false,
    },
  };

  /* -------------------- XSS-Safe Escaping & Markdown Renderer -------------------- */

  function escapeHtml(raw) {
    return String(raw ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatInlineMarkdownSafe(rawLine) {
    // 1. Escape ALL HTML entities first so zero raw HTML/XSS can ever execute.
    let safe = escapeHtml(rawLine);
    // 2. Extract inline code spans into placeholders so bold/italic rules don't touch code.
    const codeTokens = [];
    safe = safe.replace(/`([^`]+)`/g, function (_m, inner) {
      const idx = codeTokens.length;
      codeTokens.push("<code>" + inner + "</code>");
      return "\u0000CODE" + idx + "\u0000";
    });
    // 3. Bold & italic on already-escaped text.
    safe = safe.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    safe = safe.replace(/(^|[\s(])_([^_]+)_([\s).,;:!?]|$)/g, "$1<em>$2</em>$3");
    // 4. Restore inline code placeholders.
    safe = safe.replace(/\u0000CODE(\d+)\u0000/g, function (_m, idx) {
      return codeTokens[Number(idx)] || "";
    });
    return safe;
  }

  function renderMarkdownSafe(markdownText) {
    const lines = String(markdownText ?? "").replace(/\r\n/g, "\n").split("\n");
    const out = ['<div class="md-body">'];
    let inCodeBlock = false;
    let codeBuffer = [];
    let listType = null;
    let tableRows = [];

    function closeList() {
      if (listType) {
        out.push("</" + listType + ">");
        listType = null;
      }
    }

    function flushTable() {
      if (!tableRows.length) return;
      out.push('<div class="md-table-wrap"><table class="md-table">');
      tableRows.forEach(function (cells, rowIdx) {
        // Skip GFM separator row like |---|---|
        if (
          rowIdx === 1 &&
          cells.every(function (c) {
            return /^:?-{2,}:?$/.test(c.trim());
          })
        ) {
          return;
        }
        const tag = rowIdx === 0 ? "th" : "td";
        out.push(
          "<tr>" +
            cells
              .map(function (c) {
                return "<" + tag + ">" + formatInlineMarkdownSafe(c.trim()) + "</" + tag + ">";
              })
              .join("") +
            "</tr>"
        );
      });
      out.push("</table></div>");
      tableRows = [];
    }

    for (let i = 0; i < lines.length; i += 1) {
      const raw = lines[i];
      const trimmed = raw.trim();

      if (trimmed.startsWith("```")) {
        closeList();
        flushTable();
        if (!inCodeBlock) {
          inCodeBlock = true;
          codeBuffer = [];
        } else {
          out.push('<pre class="code-viewer">' + escapeHtml(codeBuffer.join("\n")) + "</pre>");
          inCodeBlock = false;
          codeBuffer = [];
        }
        continue;
      }

      if (inCodeBlock) {
        codeBuffer.push(raw);
        continue;
      }

      // GFM table rows
      if (trimmed.startsWith("|") && trimmed.endsWith("|") && trimmed.length > 2) {
        closeList();
        const inner = trimmed.slice(1, -1).replace(/\\\|/g, "&#124;");
        const cells = inner.split("|").map(function (cell) {
          return cell.replace(/&#124;/g, "|");
        });
        tableRows.push(cells);
        continue;
      } else {
        flushTable();
      }

      if (!trimmed) {
        closeList();
        continue;
      }

      if (/^---+$/.test(trimmed) || /^\*\*\*+$/.test(trimmed)) {
        closeList();
        out.push("<hr />");
        continue;
      }

      const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (headingMatch) {
        closeList();
        const level = headingMatch[1].length;
        out.push(
          "<h" + level + ">" + formatInlineMarkdownSafe(headingMatch[2]) + "</h" + level + ">"
        );
        continue;
      }

      if (trimmed.startsWith(">")) {
        closeList();
        out.push(
          "<blockquote>" +
            formatInlineMarkdownSafe(trimmed.replace(/^>\s?/, "")) +
            "</blockquote>"
        );
        continue;
      }

      const ulMatch = raw.match(/^\s*[-*]\s+(.+)$/);
      if (ulMatch) {
        if (listType !== "ul") {
          closeList();
          listType = "ul";
          out.push("<ul>");
        }
        out.push("<li>" + formatInlineMarkdownSafe(ulMatch[1]) + "</li>");
        continue;
      }

      const olMatch = raw.match(/^\s*\d+[.)]\s+(.+)$/);
      if (olMatch) {
        if (listType !== "ol") {
          closeList();
          listType = "ol";
          out.push("<ol>");
        }
        out.push("<li>" + formatInlineMarkdownSafe(olMatch[1]) + "</li>");
        continue;
      }

      closeList();
      out.push("<p>" + formatInlineMarkdownSafe(trimmed) + "</p>");
    }

    if (inCodeBlock && codeBuffer.length) {
      out.push('<pre class="code-viewer">' + escapeHtml(codeBuffer.join("\n")) + "</pre>");
    }
    closeList();
    flushTable();
    out.push("</div>");
    return out.join("");
  }

  function renderDiffSafe(diffText) {
    if (!diffText || !diffText.trim()) {
      return '<span class="empty-hint">(sin cambios en campusflow/ o tests/)</span>';
    }
    return String(diffText)
      .split("\n")
      .map(function (line) {
        const escaped = escapeHtml(line);
        if (line.startsWith("diff --git") || line.startsWith("--- ") || line.startsWith("+++ ")) {
          return '<span class="diff-line-hdr">' + escaped + "</span>";
        }
        if (line.startsWith("@@")) {
          return '<span class="diff-line-hunk">' + escaped + "</span>";
        }
        if (line.startsWith("+")) {
          return '<span class="diff-line-add">' + escaped + "</span>";
        }
        if (line.startsWith("-")) {
          return '<span class="diff-line-del">' + escaped + "</span>";
        }
        return escaped + "\n";
      })
      .join("");
  }

  /* -------------------- Status Badge Helpers -------------------- */

  function statusBadgeClass(status) {
    const s = String(status || "").toUpperCase();
    if (s === "READY_FOR_HUMAN_MERGE" || s === "PASS" || s === "APPROVED" || s === "READY") {
      return "badge-green";
    }
    if (
      s === "CLARIFICATION_REQUIRED" ||
      s === "AWAITING_PLAN_APPROVAL" ||
      s === "AWAITING_HUMAN_REVIEW" ||
      s === "AWAITING_RELEASE_GATE" ||
      s === "MODIFIED" ||
      s === "DEFERRED" ||
      s === "INCOMPLETE"
    ) {
      return "badge-amber";
    }
    if (
      s === "VERIFICATION_FAILED" ||
      s === "PLAN_REJECTED" ||
      s === "RELEASE_BLOCKED" ||
      s === "REJECTED" ||
      s === "FAIL" ||
      s === "BLOCKED" ||
      s === "CHANGES_REQUESTED"
    ) {
      return "badge-red";
    }
    if (
      s === "PLANNING" ||
      s === "IMPLEMENTING" ||
      s === "VERIFICATION_RUNNING" ||
      s === "INDEPENDENT_REVIEW" ||
      s === "FIX_IN_PROGRESS" ||
      s === "EVIDENCE_PACKAGING"
    ) {
      return "badge-blue";
    }
    return "badge-neutral";
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return n + " B";
    return (n / 1024).toFixed(1) + " KB";
  }

  function formatTimestamp(iso) {
    if (!iso) return "—";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
    } catch (_e) {
      return String(iso);
    }
  }

  /* -------------------- API Client & Busy / Error Handling -------------------- */

  function setBusy(active, title, detail) {
    stateStore.busy = active;
    const banner = document.getElementById("busy-banner");
    const titleEl = document.getElementById("busy-banner-title");
    const detailEl = document.getElementById("busy-banner-detail");
    const timerEl = document.getElementById("busy-banner-timer");

    if (stateStore.busyTimerId) {
      clearInterval(stateStore.busyTimerId);
      stateStore.busyTimerId = null;
    }

    if (active) {
      titleEl.textContent = title || "Ejecutando etapa...";
      detailEl.textContent = detail || "Procesando solicitud en factory_app...";
      timerEl.textContent = "0.0s";
      stateStore.busyStartedAt = Date.now();
      banner.classList.remove("hidden");
      stateStore.busyTimerId = setInterval(function () {
        const elapsed = ((Date.now() - stateStore.busyStartedAt) / 1000).toFixed(1);
        timerEl.textContent = elapsed + "s";
      }, 150);
    } else {
      banner.classList.add("hidden");
    }
    renderPipeline();
  }

  function showErrorBanner(title, detail, isRateLimit, retryFn) {
    const banner = document.getElementById("error-banner");
    const titleEl = document.getElementById("error-banner-title");
    const detailEl = document.getElementById("error-banner-detail");
    const retryBtn = document.getElementById("btn-retry-last");

    banner.classList.toggle("rate-limit", Boolean(isRateLimit));
    titleEl.textContent = title;
    detailEl.textContent = detail;
    stateStore.lastRetryAction = typeof retryFn === "function" ? retryFn : null;
    retryBtn.classList.toggle("hidden", !stateStore.lastRetryAction);
    banner.classList.remove("hidden");
  }

  function hideErrorBanner() {
    document.getElementById("error-banner").classList.add("hidden");
  }

  function showToast(title, detail) {
    const banner = document.getElementById("toast-banner");
    document.getElementById("toast-banner-title").textContent = title;
    document.getElementById("toast-banner-detail").textContent = " — " + (detail || "");
    banner.classList.remove("hidden");
  }

  async function apiFetch(url, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (opts.body && typeof opts.body === "object" && !(opts.body instanceof FormData)) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(url, opts);
    let data = null;
    const contentType = resp.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      data = await resp.json();
    } else {
      data = { detail: await resp.text() };
    }
    if (!resp.ok) {
      const err = new Error(
        typeof data?.detail === "string"
          ? data.detail
          : JSON.stringify(data?.detail || data || resp.statusText)
      );
      err.status = resp.status;
      err.errorCode = data?.error_code || null;
      err.payload = data;
      throw err;
    }
    return data;
  }

  async function executeStageAction(label, detail, requestFn, preferredArtifact) {
    if (stateStore.busy) return;
    hideErrorBanner();
    setBusy(true, label, detail);
    try {
      const response = await requestFn();
      await refreshWorkspace(stateStore.selectedChangeId, preferredArtifact);
      const newStatus = response?.state?.status || stateStore.runDetail?.state?.status || "";
      showToast(label, newStatus ? "Estado actual: " + newStatus : "Completado");
    } catch (err) {
      await refreshWorkspace(stateStore.selectedChangeId);
      if (err.status === 429 || err.errorCode === "RATE_LIMIT_EXHAUSTED") {
        showErrorBanner(
          "HTTP 429 — Límite de cuota Gemini alcanzado (Checkpoint guardado)",
          err.message,
          true,
          function () {
            executeStageAction(label, detail, requestFn, preferredArtifact);
          }
        );
      } else if (err.status === 409 || err.errorCode === "GATE_BLOCKED") {
        showErrorBanner(
          "HTTP 409 — Bloqueado por Gate / Regla de Estado (GateBlockedError)",
          err.message,
          false,
          null
        );
      } else {
        showErrorBanner(
          "Error (" + (err.status || "Red") + ") en " + label,
          err.message,
          false,
          function () {
            executeStageAction(label, detail, requestFn, preferredArtifact);
          }
        );
      }
    } finally {
      setBusy(false);
    }
  }

  /* -------------------- Data Loading -------------------- */

  async function loadContextAndRuns() {
    const [ctx, runsPayload] = await Promise.all([
      apiFetch("/api/context"),
      apiFetch("/api/runs"),
    ]);
    stateStore.context = ctx;
    stateStore.runs = runsPayload.runs || [];
    renderGitSidebar(ctx.git);
    renderRunsSidebar();
  }

  async function loadRunDetail(changeId, preferredArtifact) {
    if (!changeId) {
      stateStore.runDetail = null;
      renderActiveRun();
      return;
    }
    const detail = await apiFetch("/api/runs/" + encodeURIComponent(changeId));
    stateStore.selectedChangeId = detail.change_id;
    stateStore.runDetail = detail;

    // Seed triage draft once per run from recorded decisions or detected findings
    if (!stateStore.triageDraftsByRun[detail.change_id]) {
      const recorded = detail.recorded_review_decisions?.findings;
      const detected = detail.detected_findings || [];
      const initialItems =
        Array.isArray(recorded) && recorded.length
          ? recorded.map(function (f) {
              return Object.assign({}, f);
            })
          : detected.map(function (f) {
              return {
                finding_id: f.finding_id,
                source: f.source || "reviewer",
                severity: f.severity || "SHOULD FIX",
                decision: f.severity === "MUST FIX" ? "ACCEPTED" : "DEFERRED",
                summary: f.summary || "",
                reason: "",
              };
            });
      stateStore.triageDraftsByRun[detail.change_id] = {
        approveClean: initialItems.length === 0,
        overallReason: detail.recorded_review_decisions?.reason || "",
        recordedBy:
          detail.recorded_review_decisions?.recorded_by ||
          "Erick Ricardo Vega Nolasco (Human Reviewer)",
        findings: initialItems,
      };
    }

    renderRunsSidebar();
    renderActiveRun();
    renderArtifactsList();
    renderTimelineAndMetrics();

    const availableNames = (detail.artifacts || []).map(function (a) {
      return a.name;
    });
    let targetArtifact = preferredArtifact || stateStore.selectedArtifactName;
    if (!targetArtifact || !availableNames.includes(targetArtifact)) {
      targetArtifact = availableNames.includes("00-change-request.md")
        ? "00-change-request.md"
        : availableNames[0] || null;
    }
    if (targetArtifact) {
      await openArtifact(detail.change_id, targetArtifact, false);
    } else {
      stateStore.selectedArtifactName = null;
      stateStore.artifactCache = null;
      renderArtifactViewer();
    }
  }

  async function refreshWorkspace(targetChangeId, preferredArtifact) {
    await loadContextAndRuns();
    const desired =
      targetChangeId ||
      stateStore.selectedChangeId ||
      (stateStore.runs[0] ? stateStore.runs[0].change_id : null);
    if (desired) {
      await loadRunDetail(desired, preferredArtifact);
    } else {
      stateStore.runDetail = null;
      renderActiveRun();
    }
  }

  async function loadGitDiffPane() {
    const data = await apiFetch("/api/git/diff");
    renderGitSidebar(data);
    document.getElementById("gitdiff-branch-label").textContent =
      "Rama actual: " + (data.branch || "unknown");

    const statParts = [];
    if (data.status_short) {
      statParts.push("# git status --short\n" + data.status_short);
    }
    if (data.stat) {
      statParts.push("# git diff HEAD --stat\n" + data.stat);
    }
    document.getElementById("gitdiff-stat-output").textContent =
      statParts.length ? statParts.join("\n\n") : "(working tree limpio — sin cambios sin commitear)";

    document.getElementById("gitdiff-patch-output").innerHTML = renderDiffSafe(data.diff || "");
  }

  async function openArtifact(changeId, filename, switchTab) {
    if (switchTab) {
      activateInspectorTab("artifacts");
    }
    const payload = await apiFetch(
      "/api/runs/" +
        encodeURIComponent(changeId) +
        "/artifact?name=" +
        encodeURIComponent(filename)
    );
    stateStore.selectedArtifactName = payload.name;
    stateStore.artifactCache = payload;
    renderArtifactsList();
    renderArtifactViewer();
  }

  /* -------------------- Sidebar & Inspector Renderers -------------------- */

  function renderGitSidebar(gitInfo) {
    if (!gitInfo) return;
    const branch = gitInfo.branch || "unknown";
    document.getElementById("header-git-branch").textContent = branch;
    document.getElementById("sidebar-git-branch").textContent = branch;

    const cleanEl = document.getElementById("sidebar-git-clean");
    const statEl = document.getElementById("sidebar-git-stat");
    if (gitInfo.has_changes) {
      cleanEl.textContent = "Con cambios";
      cleanEl.className = "badge badge-amber";
      statEl.textContent = gitInfo.stat || gitInfo.status_short || "";
      statEl.classList.remove("hidden");
    } else {
      cleanEl.textContent = "Limpio";
      cleanEl.className = "badge badge-green";
      statEl.classList.add("hidden");
    }
  }

  function renderRunsSidebar() {
    const container = document.getElementById("runs-list");
    if (!stateStore.runs.length) {
      container.innerHTML =
        '<div class="empty-hint">No hay runs en <code>runs/</code>. Haz clic en "+ Iniciar Run".</div>';
      return;
    }

    container.innerHTML = stateStore.runs
      .map(function (run) {
        const isActive = run.change_id === stateStore.selectedChangeId;
        const badgeCls = statusBadgeClass(run.status);
        return (
          '<button type="button" class="run-item ' +
          (isActive ? "active" : "") +
          '" data-run-id="' +
          escapeHtml(run.change_id) +
          '">' +
          '<div class="run-item-top">' +
          '<span class="run-item-id">' +
          escapeHtml(run.change_id) +
          "</span>" +
          '<span class="badge ' +
          badgeCls +
          '">' +
          escapeHtml(run.status) +
          "</span>" +
          "</div>" +
          '<div class="run-item-title">' +
          escapeHtml(run.title || run.change_id) +
          "</div>" +
          '<div class="run-item-meta">' +
          "<span>Verif: " +
          escapeHtml(run.verification) +
          "</span>" +
          "<span>· Rev: " +
          escapeHtml(run.review) +
          "</span>" +
          "<span>· Sec: " +
          escapeHtml(run.security) +
          "</span>" +
          "</div>" +
          "</button>"
        );
      })
      .join("");

    container.querySelectorAll("[data-run-id]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const cid = btn.getAttribute("data-run-id");
        hideErrorBanner();
        loadRunDetail(cid);
      });
    });
  }

  function renderArtifactsList() {
    const listEl = document.getElementById("artifact-list");
    const countEl = document.getElementById("tab-count-artifacts");
    const artifacts = stateStore.runDetail?.artifacts || [];
    countEl.textContent = String(artifacts.length);

    if (!artifacts.length) {
      listEl.innerHTML = '<div class="empty-hint">Sin artefactos en este run.</div>';
      return;
    }

    listEl.innerHTML = artifacts
      .map(function (art) {
        const active = art.name === stateStore.selectedArtifactName;
        return (
          '<button type="button" class="artifact-item-btn ' +
          (active ? "active" : "") +
          '" data-artifact-name="' +
          escapeHtml(art.name) +
          '" title="' +
          escapeHtml(art.name + " (" + formatBytes(art.size_bytes) + ")") +
          '">' +
          escapeHtml(art.name) +
          "</button>"
        );
      })
      .join("");

    listEl.querySelectorAll("[data-artifact-name]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const name = btn.getAttribute("data-artifact-name");
        if (stateStore.selectedChangeId && name) {
          openArtifact(stateStore.selectedChangeId, name, false);
        }
      });
    });
  }

  function renderArtifactViewer() {
    const viewerEl = document.getElementById("artifact-viewer");
    const nameEl = document.getElementById("viewer-filename");
    const metaEl = document.getElementById("viewer-meta");
    const rawBtn = document.getElementById("btn-toggle-raw");
    const art = stateStore.artifactCache;

    if (!art) {
      nameEl.textContent = "Selecciona un artefacto";
      metaEl.textContent = "";
      rawBtn.classList.add("hidden");
      viewerEl.innerHTML =
        '<p class="empty-hint">Haz clic en cualquier archivo generado en <code>runs/&lt;CR-ID&gt;/</code>.</p>';
      return;
    }

    nameEl.textContent = art.name;
    metaEl.textContent = art.kind.toUpperCase() + " · " + formatBytes(art.size_bytes);

    if (art.kind === "markdown") {
      rawBtn.classList.remove("hidden");
      rawBtn.textContent = stateStore.showRawArtifact ? "Ver Renderizado" : "Ver Fuente Raw";
      if (stateStore.showRawArtifact) {
        viewerEl.innerHTML = '<pre class="code-viewer">' + escapeHtml(art.content) + "</pre>";
      } else {
        viewerEl.innerHTML = renderMarkdownSafe(art.content);
      }
    } else if (art.kind === "json") {
      rawBtn.classList.add("hidden");
      const formatted =
        art.parsed_json !== null
          ? JSON.stringify(art.parsed_json, null, 2)
          : String(art.content || "");
      viewerEl.innerHTML = '<pre class="code-viewer">' + escapeHtml(formatted) + "</pre>";
    } else {
      rawBtn.classList.add("hidden");
      viewerEl.innerHTML = '<pre class="code-viewer">' + escapeHtml(art.content) + "</pre>";
    }
  }

  function renderTimelineAndMetrics() {
    const metricsEl = document.getElementById("metrics-grid");
    const timelineEl = document.getElementById("timeline-list");
    const st = stateStore.runDetail?.state;

    if (!st) {
      metricsEl.innerHTML = "";
      timelineEl.innerHTML = '<div class="empty-hint">Selecciona un run.</div>';
      return;
    }

    const m = st.metrics || {};
    const cards = [
      { label: "Verificaciones", value: m.verification_runs ?? 0 },
      { label: "Verif PASS", value: m.verification_passes ?? 0 },
      { label: "Verif FAIL", value: m.verification_failures ?? 0 },
      { label: "Review Runs", value: m.review_runs ?? 0 },
      { label: "Security Runs", value: m.security_runs ?? 0 },
      { label: "Fix Cycles", value: m.fix_cycles ?? 0 },
      { label: "Retries 429", value: m.rate_limit_retries ?? 0 },
      { label: "Iteraciones", value: st.iterations ?? 0 },
    ];

    metricsEl.innerHTML = cards
      .map(function (c) {
        return (
          '<div class="metric-card">' +
          '<div class="metric-value">' +
          escapeHtml(c.value) +
          "</div>" +
          '<div class="metric-label">' +
          escapeHtml(c.label) +
          "</div>" +
          "</div>"
        );
      })
      .join("");

    const history = Array.isArray(st.history) ? st.history : [];
    if (!history.length) {
      timelineEl.innerHTML =
        '<div class="empty-hint">Aún no hay transiciones registradas en <code>history[]</code>.</div>';
      return;
    }

    timelineEl.innerHTML = history
      .slice()
      .reverse()
      .map(function (item) {
        const actor = item.actor || "factory";
        const isHuman = String(item.note || "").startsWith("Human gate");
        const isRateLimit = String(item.event_type || "").includes("RATE_LIMIT");
        const cls = isRateLimit
          ? "ratelimit-event"
          : isHuman
            ? "human-event"
            : "";
        return (
          '<div class="timeline-item ' +
          cls +
          '">' +
          '<div class="timeline-top">' +
          "<span><code>" +
          escapeHtml(item.from_status || "—") +
          "</code> → <code>" +
          escapeHtml(item.to_status || "—") +
          "</code> · <strong>" +
          escapeHtml(actor) +
          "</strong></span>" +
          '<span class="timeline-time">' +
          escapeHtml(formatTimestamp(item.timestamp)) +
          "</span>" +
          "</div>" +
          (item.note
            ? '<div class="timeline-note">' + escapeHtml(item.note) + "</div>"
            : "") +
          "</div>"
        );
      })
      .join("");
  }

  /* -------------------- Center Pipeline Renderer (11 Steps) -------------------- */

  function hasArtifact(name) {
    const list = stateStore.runDetail?.artifacts || [];
    return list.some(function (a) {
      return a.name === name;
    });
  }

  function artifactChipHtml(filename, label) {
    if (!hasArtifact(filename)) return "";
    return (
      '<button type="button" class="artifact-chip" data-open-artifact="' +
      escapeHtml(filename) +
      '">📄 ' +
      escapeHtml(label || filename) +
      "</button>"
    );
  }

  function renderActiveRun() {
    const emptyEl = document.getElementById("no-run-selected");
    const containerEl = document.getElementById("active-run-container");
    const detail = stateStore.runDetail;

    if (!detail) {
      emptyEl.classList.remove("hidden");
      containerEl.classList.add("hidden");
      return;
    }

    emptyEl.classList.add("hidden");
    containerEl.classList.remove("hidden");

    const st = detail.state;
    document.getElementById("run-header-id").textContent = detail.change_id;
    const statusEl = document.getElementById("run-header-status");
    statusEl.textContent = st.status;
    statusEl.className = "badge " + statusBadgeClass(st.status);
    document.getElementById("run-header-iter").textContent =
      "Iteraciones: " + String(st.iterations ?? 0);
    document.getElementById("run-header-title").textContent = detail.title || detail.change_id;

    const gates = st.human_gates || {};
    const pills = [
      { k: "Req Gate", v: gates.requirements || "PENDING" },
      { k: "Plan Gate", v: gates.plan || "PENDING" },
      { k: "Verif", v: st.verification || "NOT_RUN" },
      { k: "Review", v: st.review || "NOT_RUN" },
      { k: "Security", v: st.security || "NOT_RUN" },
      { k: "Review Gate", v: gates.review || "PENDING" },
      { k: "Release Gate", v: gates.release || "PENDING" },
    ];
    document.getElementById("run-header-pills").innerHTML = pills
      .map(function (p) {
        return (
          '<span class="badge ' +
          statusBadgeClass(p.v) +
          '">' +
          escapeHtml(p.k + ": " + p.v) +
          "</span>"
        );
      })
      .join("");

    document
      .getElementById("merge-human-banner")
      .classList.toggle("hidden", st.status !== "READY_FOR_HUMAN_MERGE");

    const cpBanner = document.getElementById("checkpoint-banner");
    if (st.checkpoint && st.status !== "READY_FOR_HUMAN_MERGE") {
      document.getElementById("checkpoint-banner-text").textContent =
        "Etapa: " +
        (st.checkpoint.stage || "—") +
        " · Intentos: " +
        (st.checkpoint.attempts || "—") +
        " · Registrado: " +
        formatTimestamp(st.checkpoint.recorded_at) +
        ". Puedes reanudar directamente desde la tarjeta activa abajo.";
      cpBanner.classList.remove("hidden");
    } else {
      cpBanner.classList.add("hidden");
    }

    renderPipeline();
  }

  function stepButtonAttrs(allowed, disabledTooltip) {
    if (stateStore.busy) {
      return 'disabled title="Hay una etapa en ejecución; espera a que finalice."';
    }
    if (allowed) {
      return "";
    }
    if (stateStore.demoGuardrails) {
      return (
        'title="[Modo Demo Guardrails activo] Haz clic para verificar el bloqueo real HTTP 409 del backend: ' +
        escapeHtml(disabledTooltip) +
        '"'
      );
    }
    return 'disabled title="' + escapeHtml(disabledTooltip) + '"';
  }

  function renderPipeline() {
    const stepsEl = document.getElementById("pipeline-steps");
    const detail = stateStore.runDetail;
    if (!detail || !stepsEl) return;

    const cid = detail.change_id;
    const st = detail.state;
    const status = st.status;
    const gates = st.human_gates || {};
    const isTerminal = status === "READY_FOR_HUMAN_MERGE";
    const recordedReview = detail.recorded_review_decisions;
    const hasAcceptedMustFix =
      Array.isArray(recordedReview?.accepted_must_fix_ids) &&
      recordedReview.accepted_must_fix_ids.length > 0;
    const readiness = detail.release_readiness || { ready: false, checks: {}, blockers: [] };
    const draft = stateStore.triageDraftsByRun[cid] || {
      approveClean: true,
      overallReason: "",
      recordedBy: "Erick Ricardo Vega Nolasco (Human Reviewer)",
      findings: [],
    };

    const htmlParts = [];

    /* --- STEP 1: Start (INTAKE_PENDING) --- */
    htmlParts.push(
      '<article class="step-card step-done">' +
        '<div class="step-header">' +
        '<div class="step-title-group">' +
        '<span class="step-num">1</span>' +
        '<div><h3 class="step-title">Run Inicializado (<code>INTAKE_PENDING</code>)</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">Factory State</span>' +
        '<span class="perm-chip">freeze: 00-change-request.md</span>' +
        "</div></div></div>" +
        '<span class="badge badge-green">INICIALIZADO</span>' +
        "</div>" +
        '<p class="step-desc">Change Request congelado en <code>runs/' +
        escapeHtml(cid) +
        '/00-change-request.md</code> con estado auditable inicial.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("00-change-request.md") +
        artifactChipHtml("factory-state.json") +
        "</div>" +
        "</article>"
    );

    /* --- STEP 2: Intake Agent + Ambiguity Detour (Product Owner) --- */
    const intakeAllowed = !isTerminal && status === "INTAKE_PENDING";
    const isClarification = status === "CLARIFICATION_REQUIRED";
    const step2Cls = isClarification
      ? "step-warning step-current"
      : intakeAllowed
        ? "step-current"
        : hasArtifact("01-intake-report.md")
          ? "step-done"
          : "";

    let poDetourHtml = "";
    if (isClarification || hasArtifact("human-requirements-decision.json") || stateStore.demoGuardrails) {
      const poAllowed = !isTerminal && isClarification;
      const poHint = "Disponible únicamente cuando Intake detiene el flujo en CLARIFICATION_REQUIRED.";
      poDetourHtml =
        '<div class="detour-box">' +
        "<h4>⚠ Desvío por Ambigüedad — Human Gate: Product Owner (<code>requirements</code>)</h4>" +
        '<div class="role-callout">' +
        "<span><strong>Rol obligatorio:</strong> Product Owner (Giuseph Alexis Chan Torres)</span>" +
        '<span class="badge ' +
        statusBadgeClass(gates.requirements) +
        '">' +
        escapeHtml(gates.requirements || "PENDING") +
        "</span></div>" +
        (isClarification || stateStore.demoGuardrails
          ? '<form class="gate-form" id="form-gate-requirements">' +
            '<div class="form-row-2">' +
            '<div><label class="field-label">Decisión de Product Owner</label>' +
            '<select class="input-control" name="decision">' +
            '<option value="APPROVED">APPROVED (Definir política determinista y continuar)</option>' +
            '<option value="MODIFIED">MODIFIED (Acotar alcance y continuar a Planner)</option>' +
            '<option value="REJECTED">REJECTED (Rechazar CR -> PLAN_REJECTED)</option>' +
            "</select></div>" +
            '<div><label class="field-label">Registrado por</label>' +
            '<input type="text" class="input-control" name="recorded_by" value="Product Owner (Giuseph Alexis Chan Torres)" /></div>' +
            "</div>" +
            '<div><label class="field-label">Política determinista / Razón obligatoria (*)</label>' +
            '<textarea class="input-control" name="reason" rows="3" required placeholder="Especifica la regla de negocio determinista que resuelve la ambigüedad del CR..."></textarea></div>' +
            '<div class="step-controls" style="border:none;padding-top:0">' +
            '<span class="lock-reason">' +
            (poAllowed ? "Listo para registrar aclaración auditable." : escapeHtml(poHint)) +
            "</span>" +
            '<button type="submit" class="btn btn-warning btn-sm" ' +
            stepButtonAttrs(poAllowed, poHint) +
            ">Registrar Decisión Product Owner</button>" +
            "</div></form>"
          : '<p class="step-desc" style="margin:6px 0 0">Política del Product Owner registrada en <code>human-requirements-decision.json</code>.</p>') +
        "</div>";
    }

    htmlParts.push(
      '<article class="step-card ' +
        step2Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">2</span>' +
        '<div><h3 class="step-title">Intake Agent &amp; Clarificación de Requisitos</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">IntakeAgent</span>' +
        '<span class="perm-chip">read-only</span>' +
        (isClarification
          ? '<span class="actor-chip human-role">Gate: Product Owner</span>'
          : "") +
        "</div></div></div>" +
        '<span class="badge ' +
        (isClarification
          ? "badge-amber"
          : hasArtifact("01-intake-report.md")
            ? "badge-green"
            : "badge-neutral") +
        '">' +
        (isClarification
          ? "CLARIFICATION_REQUIRED"
          : hasArtifact("01-intake-report.md")
            ? "COMPLETADO"
            : "PENDIENTE") +
        "</span></div>" +
        '<p class="step-desc">Analiza el CR contra <code>docs/REQUIREMENTS.md</code> y <code>docs/SPEC.md</code> sin tocar código. Si detecta ambigüedad, detiene el flujo para el Product Owner.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("01-intake-report.md") +
        artifactChipHtml("human-requirements-decision.json") +
        "</div>" +
        '<div class="step-controls">' +
        '<span class="lock-reason">' +
        (intakeAllowed
          ? "Listo para ejecutar IntakeAgent."
          : "Requiere estado INTAKE_PENDING (actual: " + escapeHtml(status) + ").") +
        "</span>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-intake" ' +
        stepButtonAttrs(
          intakeAllowed,
          "IntakeAgent solo se ejecuta en estado INTAKE_PENDING."
        ) +
        ">▶ Ejecutar IntakeAgent</button>" +
        "</div>" +
        poDetourHtml +
        "</article>"
    );

    /* --- STEP 3: Planner Agent --- */
    const plannerAllowed =
      !isTerminal &&
      (status === "PLANNING" || status === "AWAITING_PLAN_APPROVAL") &&
      hasArtifact("01-intake-report.md");
    const step3Cls =
      status === "PLANNING"
        ? "step-current"
        : hasArtifact("02-plan.md")
          ? "step-done"
          : "";
    const plannerTooltip = isClarification
      ? "Bloqueado: Product Owner debe resolver CLARIFICATION_REQUIRED antes de planificar."
      : "Requiere 01-intake-report.md y estado PLANNING.";

    htmlParts.push(
      '<article class="step-card ' +
        step3Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">3</span>' +
        '<div><h3 class="step-title">Planner Agent</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">PlannerAgent</span>' +
        '<span class="perm-chip">read-only</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        (hasArtifact("02-plan.md") ? "badge-green" : "badge-neutral") +
        '">' +
        (hasArtifact("02-plan.md") ? "02-plan.md LISTO" : "PENDIENTE") +
        "</span></div>" +
        '<p class="step-desc">Diseña el plan de implementación respetando <code>API -&gt; Service -&gt; Repository</code> sin modificar archivos.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("02-plan.md") +
        "</div>" +
        '<div class="step-controls">' +
        '<span class="lock-reason">' +
        (plannerAllowed ? "Listo para generar 02-plan.md." : escapeHtml(plannerTooltip)) +
        "</span>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-planner" ' +
        stepButtonAttrs(plannerAllowed, plannerTooltip) +
        ">▶ Ejecutar PlannerAgent</button>" +
        "</div></article>"
    );

    /* --- STEP 4: Human Gate 1 — Plan Approval (Tech Lead) --- */
    const planGateAllowed =
      !isTerminal &&
      (status === "AWAITING_PLAN_APPROVAL" || status === "PLAN_REJECTED") &&
      hasArtifact("02-plan.md");
    const step4Cls =
      status === "AWAITING_PLAN_APPROVAL"
        ? "step-current step-warning"
        : gates.plan === "APPROVED"
          ? "step-done"
          : gates.plan === "REJECTED"
            ? "step-danger"
            : "";
    const planGateTooltip = "Requiere 02-plan.md generado y estado AWAITING_PLAN_APPROVAL.";

    htmlParts.push(
      '<article class="step-card ' +
        step4Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">4</span>' +
        '<div><h3 class="step-title">Human Gate 1 — Aprobación del Plan</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip human-role">Tech Lead (Aldrin Enrique Novelo Góngora)</span>' +
        '<span class="perm-chip">human-gate: plan</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        statusBadgeClass(gates.plan) +
        '">' +
        escapeHtml(gates.plan || "PENDING") +
        "</span></div>" +
        '<p class="step-desc">El Tech Lead audita <code>02-plan.md</code> antes de autorizar cualquier escritura de código por <code>CoderAgent</code>.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("02-plan.md", "Revisar 02-plan.md") +
        artifactChipHtml("03-human-plan-decision.json") +
        "</div>" +
        (planGateAllowed || stateStore.demoGuardrails
          ? '<form class="gate-form" id="form-gate-plan">' +
            '<div class="role-callout">' +
            "<span><strong>Decisor obligatorio:</strong> Tech Lead · Aldrin Enrique Novelo Góngora</span>" +
            "</div>" +
            '<div class="form-row-2">' +
            '<div><label class="field-label">Decisión</label>' +
            '<select class="input-control" name="decision">' +
            '<option value="APPROVED">APPROVED (Autorizar CoderAgent)</option>' +
            '<option value="REJECTED">REJECTED (Bloquear plan -> PLAN_REJECTED)</option>' +
            "</select></div>" +
            '<div><label class="field-label">Registrado por</label>' +
            '<input type="text" class="input-control" name="recorded_by" value="Aldrin Enrique Novelo Góngora (Tech Lead)" /></div>' +
            "</div>" +
            '<div><label class="field-label">Justificación técnica obligatoria (*)</label>' +
            '<textarea class="input-control" name="reason" rows="2" required placeholder="Ej. Plan alineado a API -> Service -> Repository y criterios de aceptación..."></textarea></div>' +
            '<div class="step-controls" style="border:none;padding-top:0">' +
            '<span class="lock-reason">' +
            (planGateAllowed ? "Esperando decisión del Tech Lead." : escapeHtml(planGateTooltip)) +
            "</span>" +
            '<button type="submit" class="btn btn-success btn-sm" ' +
            stepButtonAttrs(planGateAllowed, planGateTooltip) +
            ">Registrar Gate de Plan</button></div></form>"
          : '<div class="step-controls"><span class="lock-reason">' +
            (gates.plan === "APPROVED"
              ? "Plan aprobado por Tech Lead (03-human-plan-decision.json)."
              : escapeHtml(planGateTooltip)) +
            "</span></div>") +
        "</article>"
    );

    /* --- STEP 5: Coder Agent --- */
    const isPreFixVerifFailed = status === "VERIFICATION_FAILED" && !hasAcceptedMustFix;
    const coderAllowed =
      !isTerminal &&
      gates.plan === "APPROVED" &&
      (status === "IMPLEMENTING" || isPreFixVerifFailed || status === "VERIFICATION_RUNNING");
    const step5Cls =
      status === "IMPLEMENTING" || isPreFixVerifFailed
        ? "step-current" + (isPreFixVerifFailed ? " step-warning" : "")
        : hasArtifact("04-coder-report.md")
          ? "step-done"
          : "";
    const coderTooltip =
      gates.plan !== "APPROVED"
        ? "Bloqueado por Gate: el Tech Lead debe aprobar el gate 'plan' (APPROVED) antes de ejecutar CoderAgent."
        : "CoderAgent solo corre en IMPLEMENTING o reintento desde VERIFICATION_FAILED.";

    htmlParts.push(
      '<article class="step-card ' +
        step5Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">5</span>' +
        '<div><h3 class="step-title">Coder Agent</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">CoderAgent</span>' +
        '<span class="perm-chip">bounded-write: campusflow/, tests/product/</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        (hasArtifact("04-coder-report.md") ? "badge-green" : "badge-neutral") +
        '">' +
        (isPreFixVerifFailed
          ? "RETRY PENDIENTE"
          : hasArtifact("04-coder-report.md")
            ? "04-coder-report.md"
            : "PENDIENTE") +
        "</span></div>" +
        '<p class="step-desc">Implementa únicamente el plan aprobado usando herramientas acotadas a <code>campusflow/</code> y <code>tests/product/</code> (prohibido editar <code>docs/</code> o debilitar tests).</p>' +
        (isPreFixVerifFailed
          ? '<div class="loop-callout">↻ <strong>Loop de recuperación activo:</strong> <code>05-verification.txt</code> falló. Al re-ejecutar <code>CoderAgent</code> se inyecta el reporte de fallo para corregirlo sin debilitar tests.</div>'
          : "") +
        '<div class="step-links" style="margin-top:8px">' +
        artifactChipHtml("04-coder-report.md") +
        "</div>" +
        '<div class="step-controls">' +
        '<span class="lock-reason">' +
        (coderAllowed ? "Plan aprobado: CoderAgent habilitado." : escapeHtml(coderTooltip)) +
        "</span>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-coder" ' +
        stepButtonAttrs(coderAllowed, coderTooltip) +
        ">" +
        (isPreFixVerifFailed ? "↻ Re-ejecutar CoderAgent (Fix Verif)" : "▶ Ejecutar CoderAgent") +
        "</button></div></article>"
    );

    /* --- STEP 6: Deterministic Verification + TestAnalyst --- */
    const verifAllowed =
      !isTerminal &&
      gates.plan === "APPROVED" &&
      (status === "VERIFICATION_RUNNING" ||
        status === "IMPLEMENTING" ||
        isPreFixVerifFailed ||
        status === "INDEPENDENT_REVIEW");
    const step6Cls =
      status === "VERIFICATION_RUNNING"
        ? "step-current"
        : status === "VERIFICATION_FAILED" && !hasAcceptedMustFix
          ? "step-danger step-current"
          : st.verification === "PASS"
            ? "step-done"
            : "";
    const verifTooltip =
      gates.plan !== "APPROVED"
        ? "Bloqueado: requiere aprobación previa del Plan Gate."
        : "Disponible tras ejecutar CoderAgent (VERIFICATION_RUNNING).";

    htmlParts.push(
      '<article class="step-card ' +
        step6Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">6</span>' +
        '<div><h3 class="step-title">Verification Gate (Determinista + TestAnalyst)</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">pytest + ruff + TestAnalystAgent</span>' +
        '<span class="perm-chip">deterministic + read-only</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        statusBadgeClass(st.verification) +
        '">' +
        escapeHtml(st.verification || "NOT_RUN") +
        "</span></div>" +
        '<p class="step-desc">Ejecuta <code>pytest -q</code> y <code>ruff check</code>. Si falla, bloquea determinísticamente el paso a Review/Security y habilita el loop a <code>CoderAgent</code>.</p>' +
        (status === "VERIFICATION_FAILED"
          ? '<div class="loop-callout">✖ <strong>VERIFICATION_FAILED:</strong> Revisa <code>' +
            (hasArtifact("10-reverification.txt") ? "10-reverification.txt" : "05-verification.txt") +
            "</code> y usa " +
            (hasAcceptedMustFix ? "el Paso 9 (Fix Cycle)" : "el Paso 5 (CoderAgent)") +
            " para corregir.</div>"
          : "") +
        '<div class="step-links" style="margin-top:8px">' +
        artifactChipHtml("05-verification.txt") +
        "</div>" +
        '<div class="step-controls">' +
        '<label class="checkbox-inline">' +
        '<input type="checkbox" id="chk-verif-det" ' +
        (stateStore.stepOptions.verifDeterministic ? "checked" : "") +
        " />" +
        "<span><code>deterministic_only</code> (omitir TestAnalyst LLM)</span>" +
        "</label>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-verification" ' +
        stepButtonAttrs(verifAllowed, verifTooltip) +
        ">▶ Ejecutar Verification</button></div></article>"
    );

    /* --- STEP 7: Independent Review & Security Gate (Separate Actions) --- */
    const revSecAllowed =
      !isTerminal &&
      st.verification === "PASS" &&
      (status === "INDEPENDENT_REVIEW" || status === "AWAITING_HUMAN_REVIEW");
    const step7Cls =
      status === "INDEPENDENT_REVIEW" ||
      (status === "AWAITING_HUMAN_REVIEW" &&
        (st.review === "NOT_RUN" || st.security === "NOT_RUN"))
        ? "step-current"
        : st.review !== "NOT_RUN" && st.security === "PASS"
          ? "step-done"
          : st.security === "BLOCKED"
            ? "step-danger"
            : "";
    const revSecTooltip =
      st.verification !== "PASS"
        ? "Bloqueado por Gate: la verificación determinista (05-verification.txt) debe estar en PASS."
        : "Disponible en INDEPENDENT_REVIEW / AWAITING_HUMAN_REVIEW.";

    htmlParts.push(
      '<article class="step-card ' +
        step7Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">7</span>' +
        '<div><h3 class="step-title">Independent Review &amp; Security Gate</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">ReviewerAgent</span>' +
        '<span class="actor-chip">SecurityAgent + Scanners</span>' +
        '<span class="perm-chip">read-only (sesiones aisladas del Coder)</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        (st.review !== "NOT_RUN" && st.security !== "NOT_RUN" ? "badge-green" : "badge-blue") +
        '">Rev: ' +
        escapeHtml(st.review) +
        " · Sec: " +
        escapeHtml(st.security) +
        "</span></div>" +
        '<p class="step-desc">Ambos agentes operan en modo <strong>estrictamente read-only</strong> y sin compartir contexto con <code>CoderAgent</code>. Ejecútalos de forma independiente:</p>' +
        '<div class="dual-subgrid">' +
        // 7A Reviewer
        '<div class="substage-box">' +
        "<div><strong>7A · Independent Reviewer</strong>" +
        '<div class="step-meta-row"><span class="badge ' +
        statusBadgeClass(st.review) +
        '">' +
        escapeHtml(st.review || "NOT_RUN") +
        "</span></div>" +
        '<p class="step-desc" style="margin:6px 0">Inspecciona requisitos, arquitectura <code>API -&gt; Service -&gt; Repository</code>, diff y tests.</p>' +
        artifactChipHtml("06-review-report.md") +
        "</div>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-review" ' +
        stepButtonAttrs(revSecAllowed, revSecTooltip) +
        ">▶ Ejecutar ReviewerAgent</button></div>" +
        // 7B Security
        '<div class="substage-box">' +
        "<div><strong>7B · Security Gate</strong>" +
        '<div class="step-meta-row"><span class="badge ' +
        statusBadgeClass(st.security) +
        '">' +
        escapeHtml(st.security || "NOT_RUN") +
        "</span></div>" +
        '<p class="step-desc" style="margin:6px 0">Ejecuta <code>Semgrep</code>, <code>pip-audit</code>, <code>Gitleaks</code> + <code>SecurityAgent</code>.</p>' +
        artifactChipHtml("07-security-report.md") +
        '<div style="margin-top:6px"><label class="checkbox-inline">' +
        '<input type="checkbox" id="chk-sec-det" ' +
        (stateStore.stepOptions.secDeterministic ? "checked" : "") +
        " />" +
        "<span><code>deterministic_only</code></span></label></div>" +
        "</div>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-security" ' +
        stepButtonAttrs(revSecAllowed, revSecTooltip) +
        ">▶ Ejecutar Security Gate</button></div>" +
        "</div></article>"
    );

    /* --- STEP 8: Human Gate 2 — Review Triage (Human Reviewer) --- */
    const triageAllowed =
      !isTerminal &&
      st.verification === "PASS" &&
      hasArtifact("06-review-report.md") &&
      (status === "AWAITING_HUMAN_REVIEW" || status === "INDEPENDENT_REVIEW");
    const step8Cls =
      status === "AWAITING_HUMAN_REVIEW" && hasArtifact("06-review-report.md")
        ? "step-current step-warning"
        : gates.review === "APPROVED"
          ? "step-done"
          : gates.review === "MODIFIED"
            ? "step-warning"
            : "";
    const triageTooltip = !hasArtifact("06-review-report.md")
      ? "Bloqueado: requiere ejecutar primero ReviewerAgent (06-review-report.md) y Verification PASS."
      : "Disponible cuando el run está en AWAITING_HUMAN_REVIEW.";

    const actionableDraftCount = (draft.findings || []).filter(function (f) {
      return (
        f.severity === "MUST FIX" &&
        (f.decision === "ACCEPTED" || f.decision === "MODIFIED")
      );
    }).length;

    const findingsRowsHtml = (draft.findings || [])
      .map(function (f, idx) {
        return (
          '<div class="finding-row-card" data-finding-idx="' +
          idx +
          '">' +
          '<div class="finding-row-header">' +
          "<span>Finding #" +
          (idx + 1) +
          "</span>" +
          '<button type="button" class="btn btn-danger btn-xs" data-remove-finding="' +
          idx +
          '">Eliminar</button>' +
          "</div>" +
          '<div class="form-row-3">' +
          '<div><label class="field-label">ID</label>' +
          '<input type="text" class="input-control" data-f-field="finding_id" value="' +
          escapeHtml(f.finding_id) +
          '" placeholder="REV-001" required /></div>' +
          '<div><label class="field-label">Source</label>' +
          '<select class="input-control" data-f-field="source">' +
          '<option value="reviewer" ' +
          (f.source === "reviewer" ? "selected" : "") +
          ">reviewer</option>" +
          '<option value="security" ' +
          (f.source === "security" ? "selected" : "") +
          ">security</option></select></div>" +
          '<div><label class="field-label">Severidad</label>' +
          '<select class="input-control" data-f-field="severity">' +
          '<option value="MUST FIX" ' +
          (f.severity === "MUST FIX" ? "selected" : "") +
          ">MUST FIX</option>" +
          '<option value="SHOULD FIX" ' +
          (f.severity === "SHOULD FIX" ? "selected" : "") +
          ">SHOULD FIX</option>" +
          '<option value="OPTIONAL" ' +
          (f.severity === "OPTIONAL" ? "selected" : "") +
          ">OPTIONAL</option></select></div>" +
          "</div>" +
          '<div class="form-row-2">' +
          '<div><label class="field-label">Decisión de Triage</label>' +
          '<select class="input-control" data-f-field="decision">' +
          '<option value="ACCEPTED" ' +
          (f.decision === "ACCEPTED" ? "selected" : "") +
          ">ACCEPTED</option>" +
          '<option value="MODIFIED" ' +
          (f.decision === "MODIFIED" ? "selected" : "") +
          ">MODIFIED</option>" +
          '<option value="DEFERRED" ' +
          (f.decision === "DEFERRED" ? "selected" : "") +
          ">DEFERRED</option>" +
          '<option value="REJECTED" ' +
          (f.decision === "REJECTED" ? "selected" : "") +
          ">REJECTED</option></select></div>" +
          '<div><label class="field-label">Razón del Human Reviewer (*)</label>' +
          '<input type="text" class="input-control" data-f-field="reason" value="' +
          escapeHtml(f.reason) +
          '" placeholder="Justificación auditable para este hallazgo..." required /></div>' +
          "</div>" +
          '<div><label class="field-label">Resumen del hallazgo (*)</label>' +
          '<input type="text" class="input-control" data-f-field="summary" value="' +
          escapeHtml(f.summary) +
          '" placeholder="Descripción concisa y archivo afectado..." required /></div>' +
          "</div>"
        );
      })
      .join("");

    htmlParts.push(
      '<article class="step-card ' +
        step8Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">8</span>' +
        '<div><h3 class="step-title">Human Gate 2 — Review Triage</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip human-role">Human Reviewer (Erick Ricardo Vega Nolasco)</span>' +
        '<span class="perm-chip">human-gate: review</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        statusBadgeClass(gates.review) +
        '">' +
        escapeHtml(gates.review || "PENDING") +
        "</span></div>" +
        '<p class="step-desc">Clasifica hallazgos de <code>06-review-report.md</code> y <code>07-security-report.md</code>, o aprueba limpio si no existen <code>MUST FIX</code> pendientes.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("08-human-review-decisions.md") +
        artifactChipHtml("08-human-review-decisions.json") +
        artifactChipHtml("11-rereview.md") +
        "</div>" +
        (triageAllowed || stateStore.demoGuardrails
          ? '<form class="gate-form" id="form-gate-review">' +
            '<div class="role-callout">' +
            "<span><strong>Decisor obligatorio:</strong> Human Reviewer · Erick Ricardo Vega Nolasco</span>" +
            '<span class="badge ' +
            (actionableDraftCount > 0 ? "badge-amber" : "badge-green") +
            '">' +
            (actionableDraftCount > 0
              ? "Resultado -> FIX_IN_PROGRESS (" + actionableDraftCount + " MUST FIX)"
              : "Resultado -> EVIDENCE_PACKAGING (APPROVED)") +
            "</span></div>" +
            (st.security === "NOT_RUN"
              ? '<div class="loop-callout" style="margin-top:0">Nota: <code>07-security-report.md</code> aún está en <code>NOT_RUN</code>. Se recomienda correr Security Gate (7B) antes de cerrar el triage.</div>'
              : "") +
            '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:space-between">' +
            '<label class="checkbox-inline">' +
            '<input type="checkbox" id="chk-approve-clean" ' +
            (draft.approveClean ? "checked" : "") +
            " />" +
            "<span><strong>Approve Clean</strong> (permitir envío con 0 hallazgos si la revisión está limpia)</span>" +
            "</label>" +
            '<div style="display:flex;gap:6px;flex-wrap:wrap">' +
            '<button type="button" class="btn btn-ghost btn-xs" id="btn-clear-findings">Limpiar lista</button>' +
            '<button type="button" class="btn btn-secondary btn-xs" id="btn-import-findings">Importar detectados (' +
            escapeHtml((detail.detected_findings || []).length) +
            ")</button>" +
            '<button type="button" class="btn btn-secondary btn-xs" id="btn-add-finding">+ Agregar Finding</button>' +
            "</div></div>" +
            '<div class="findings-list" id="triage-findings-list">' +
            findingsRowsHtml +
            "</div>" +
            '<div class="form-row-2">' +
            '<div><label class="field-label">Registrado por</label>' +
            '<input type="text" class="input-control" id="input-review-by" value="' +
            escapeHtml(draft.recordedBy) +
            '" /></div>' +
            '<div><label class="field-label">Razón global obligatoria (*)</label>' +
            '<input type="text" class="input-control" id="input-review-reason" value="' +
            escapeHtml(draft.overallReason) +
            '" placeholder="Ej. Sin hallazgos MUST FIX pendientes tras revisar 06 y 07..." required /></div>' +
            "</div>" +
            '<div class="step-controls" style="border:none;padding-top:0">' +
            '<span class="lock-reason">' +
            (triageAllowed ? "Listo para registrar 08-human-review-decisions." : escapeHtml(triageTooltip)) +
            "</span>" +
            '<button type="submit" class="btn btn-success btn-sm" ' +
            stepButtonAttrs(triageAllowed, triageTooltip) +
            ">Registrar Triage de Revisión</button></div></form>"
          : '<div class="step-controls"><span class="lock-reason">' +
            (gates.review === "APPROVED"
              ? "Revisión humana aprobada (08-human-review-decisions.md)."
              : escapeHtml(triageTooltip)) +
            "</span></div>") +
        "</article>"
    );

    /* --- STEP 9: Fix Cycle (09 / 10 / 11 + Re-run Security) --- */
    const isFixVerifFailed = status === "VERIFICATION_FAILED" && hasAcceptedMustFix;
    const fixAllowed =
      !isTerminal &&
      hasAcceptedMustFix &&
      (status === "FIX_IN_PROGRESS" || isFixVerifFailed);
    const rerunSecAfterFixAllowed =
      !isTerminal &&
      st.verification === "PASS" &&
      (hasArtifact("10-reverification.txt") || st.security !== "PASS");
    const step9Cls =
      status === "FIX_IN_PROGRESS" || isFixVerifFailed
        ? "step-current step-warning"
        : hasArtifact("11-rereview.md")
          ? "step-done"
          : "";
    const fixTooltip =
      "Solo se habilita cuando Human Gate 2 aceptó >=1 MUST FIX (estado FIX_IN_PROGRESS o VERIFICATION_FAILED en fix).";

    htmlParts.push(
      '<article class="step-card ' +
        step9Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">9</span>' +
        '<div><h3 class="step-title">Fix Cycle (Fix -&gt; Re-verify -&gt; Re-review)</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">CoderAgent -&gt; pytest/ruff -&gt; ReviewerAgent</span>' +
        '<span class="perm-chip">bounded-write + isolated re-review</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        (fixAllowed
          ? "badge-amber"
          : hasArtifact("11-rereview.md")
            ? "badge-green"
            : "badge-neutral") +
        '">' +
        (fixAllowed
          ? "FIX AUTORIZADO"
          : hasArtifact("11-rereview.md")
            ? "11-rereview.md LISTO"
            : "NO REQUERIDO") +
        "</span></div>" +
        '<p class="step-desc">Ejecuta corrección acotada (<code>09-fix-report.md</code>), re-verificación determinista (<code>10-reverification.txt</code>) y re-review aislado (<code>11-rereview.md</code>), regresando después al Paso 8 (Human Gate 2).</p>' +
        '<div class="step-links">' +
        artifactChipHtml("09-fix-report.md") +
        artifactChipHtml("10-reverification.txt") +
        artifactChipHtml("11-rereview.md") +
        "</div>" +
        '<div class="step-controls">' +
        '<label class="checkbox-inline">' +
        '<input type="checkbox" id="chk-fix-sec" ' +
        (stateStore.stepOptions.fixRerunSecurity ? "checked" : "") +
        " />" +
        "<span>Re-escanear seguridad determinista en Fix</span>" +
        "</label>" +
        '<div style="display:flex;gap:8px;flex-wrap:wrap">' +
        '<button type="button" class="btn btn-secondary btn-sm" id="btn-rerun-sec-fix" ' +
        stepButtonAttrs(
          rerunSecAfterFixAllowed,
          "Requiere verificación en PASS para re-correr Security Gate."
        ) +
        ">↻ Re-correr Security Gate</button>" +
        '<button type="button" class="btn btn-warning btn-sm" id="btn-run-fix-cycle" ' +
        stepButtonAttrs(fixAllowed, fixTooltip) +
        ">▶ Ejecutar Fix Cycle (09/10/11)</button>" +
        "</div></div></article>"
    );

    /* --- STEP 10: Evidence Packaging --- */
    const evidenceAllowed =
      !isTerminal &&
      (status === "EVIDENCE_PACKAGING" || status === "AWAITING_RELEASE_GATE");
    const step10Cls =
      status === "EVIDENCE_PACKAGING"
        ? "step-current"
        : hasArtifact("traceability.md") && hasArtifact("factory-run.json")
          ? "step-done"
          : "";
    const evidenceTooltip =
      "Requiere aprobar Human Gate 2 (estado EVIDENCE_PACKAGING) antes de empaquetar evidencia.";

    htmlParts.push(
      '<article class="step-card ' +
        step10Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">10</span>' +
        '<div><h3 class="step-title">Evidence Packaging</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip">EvidenceAgent + Consolidator</span>' +
        '<span class="perm-chip">read-only + writes traceability.md &amp; factory-run.json</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        (hasArtifact("traceability.md") ? "badge-green" : "badge-neutral") +
        '">' +
        (hasArtifact("traceability.md") ? "EMPAQUETADO" : "PENDIENTE") +
        "</span></div>" +
        '<p class="step-desc">Consolida trazabilidad extremo a extremo (CR → código → tests → review → security → gates humanos) sin fabricar evidencia ni auto-aprobar release.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("traceability.md") +
        artifactChipHtml("factory-run.json") +
        "</div>" +
        '<div class="step-controls">' +
        '<label class="checkbox-inline">' +
        '<input type="checkbox" id="chk-evid-det" ' +
        (stateStore.stepOptions.evidDeterministic ? "checked" : "") +
        " />" +
        "<span><code>deterministic_only</code> (omitir EvidenceAgent LLM)</span>" +
        "</label>" +
        '<button type="button" class="btn btn-primary btn-sm" id="btn-run-evidence" ' +
        stepButtonAttrs(evidenceAllowed, evidenceTooltip) +
        ">▶ Ejecutar Evidence Packaging</button></div></article>"
    );

    /* --- STEP 11: Human Gate 3 — Release Gate (Release Manager) --- */
    const releaseAllowed =
      !isTerminal &&
      (status === "AWAITING_RELEASE_GATE" ||
        status === "RELEASE_BLOCKED" ||
        readiness.ready);
    const step11Cls = isTerminal
      ? "step-done"
      : status === "AWAITING_RELEASE_GATE"
        ? "step-current step-warning"
        : status === "RELEASE_BLOCKED"
          ? "step-danger"
          : "";
    const releaseTooltip =
      "Requiere completar Evidence Packaging (estado AWAITING_RELEASE_GATE) y readiness en READY.";

    const checkEntries = Object.entries(readiness.checks || {});
    const readinessChecksHtml = checkEntries
      .map(function (pair) {
        const key = pair[0];
        const info = pair[1] || {};
        return (
          '<div class="readiness-item">' +
          "<span><code>" +
          escapeHtml(key) +
          "</code></span>" +
          '<span class="badge ' +
          (info.ok ? "badge-green" : "badge-red") +
          '">' +
          (info.ok ? "OK" : "BLOCKED") +
          "</span></div>"
        );
      })
      .join("");

    const blockersHtml =
      Array.isArray(readiness.blockers) && readiness.blockers.length
        ? '<ul style="margin:8px 0 0;padding-left:18px;font-size:11.5px;color:#fca5a5">' +
          readiness.blockers
            .map(function (b) {
              return "<li>" + escapeHtml(b) + "</li>";
            })
            .join("") +
          "</ul>"
        : "";

    htmlParts.push(
      '<article class="step-card ' +
        step11Cls +
        '">' +
        '<div class="step-header">' +
        '<div class="step-title-group"><span class="step-num">11</span>' +
        '<div><h3 class="step-title">Human Gate 3 — Release Gate</h3>' +
        '<div class="step-meta-row">' +
        '<span class="actor-chip human-role">Release Manager (Aldrin Enrique Novelo Góngora · rotativo)</span>' +
        '<span class="perm-chip">human-gate: release (máx: READY_FOR_HUMAN_MERGE)</span>' +
        "</div></div></div>" +
        '<span class="badge ' +
        statusBadgeClass(gates.release) +
        '">' +
        escapeHtml(gates.release || "PENDING") +
        "</span></div>" +
        '<p class="step-desc">Auditoría en vivo de <code>evaluate_release_readiness</code> (<code>--check</code>) antes de emitir <code>12-release-decision.json</code>.</p>' +
        '<div class="step-links">' +
        artifactChipHtml("12-release-decision.json") +
        artifactChipHtml("traceability.md") +
        artifactChipHtml("factory-run.json") +
        "</div>" +
        '<div class="readiness-box">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">' +
        "<span><strong>Release Readiness Check:</strong> " +
        '<span class="badge ' +
        (readiness.ready ? "badge-green" : "badge-red") +
        '">' +
        (readiness.ready ? "READY" : "NOT READY") +
        "</span></span>" +
        '<button type="button" class="btn btn-secondary btn-xs" id="btn-check-release">↻ Verificar --check en vivo</button>' +
        "</div>" +
        '<div class="readiness-grid">' +
        readinessChecksHtml +
        "</div>" +
        blockersHtml +
        "</div>" +
        (!isTerminal
          ? '<form class="gate-form" id="form-gate-release">' +
            '<div class="role-callout">' +
            "<span><strong>Decisor obligatorio:</strong> Release Manager · Aldrin Enrique Novelo Góngora (rotativo)</span>" +
            "</div>" +
            '<div class="form-row-2">' +
            '<div><label class="field-label">Decisión de Release</label>' +
            '<select class="input-control" name="decision">' +
            '<option value="APPROVED">APPROVED (-> READY_FOR_HUMAN_MERGE)</option>' +
            '<option value="REJECTED">REJECTED (-> RELEASE_BLOCKED)</option>' +
            '<option value="DEFERRED">DEFERRED (Posponer release)</option>' +
            "</select></div>" +
            '<div><label class="field-label">Registrado por</label>' +
            '<input type="text" class="input-control" name="recorded_by" value="Aldrin Enrique Novelo Góngora (Release Manager)" /></div>' +
            "</div>" +
            '<div><label class="field-label">Razón de auditoría de Release obligatoria (*)</label>' +
            '<textarea class="input-control" name="reason" rows="2" required placeholder="Ej. Todos los gates, verificación determinista, seguridad y trazabilidad auditados..."></textarea></div>' +
            '<div class="step-controls" style="border:none;padding-top:0">' +
            '<span class="lock-reason">' +
            (releaseAllowed && readiness.ready
              ? "Readiness en verde: listo para decisión del Release Manager."
              : escapeHtml(releaseTooltip)) +
            "</span>" +
            '<button type="submit" class="btn btn-success btn-sm" ' +
            stepButtonAttrs(releaseAllowed, releaseTooltip) +
            ">Registrar Release Decision</button></div></form>"
          : "") +
        "</article>"
    );

    stepsEl.innerHTML = htmlParts.join("");
    bindPipelineEvents();
  }

  /* -------------------- Event Binding for Dynamic Pipeline Controls -------------------- */

  function syncDraftFromDom() {
    const cid = stateStore.selectedChangeId;
    if (!cid || !stateStore.triageDraftsByRun[cid]) return;
    const draft = stateStore.triageDraftsByRun[cid];

    const cleanChk = document.getElementById("chk-approve-clean");
    if (cleanChk) draft.approveClean = cleanChk.checked;
    const byInput = document.getElementById("input-review-by");
    if (byInput) draft.recordedBy = byInput.value;
    const reasonInput = document.getElementById("input-review-reason");
    if (reasonInput) draft.overallReason = reasonInput.value;

    const cards = document.querySelectorAll("#triage-findings-list [data-finding-idx]");
    if (cards.length || document.getElementById("triage-findings-list")) {
      const updated = [];
      cards.forEach(function (card) {
        const getVal = function (field) {
          const el = card.querySelector('[data-f-field="' + field + '"]');
          return el ? el.value : "";
        };
        updated.push({
          finding_id: getVal("finding_id"),
          source: getVal("source"),
          severity: getVal("severity"),
          decision: getVal("decision"),
          reason: getVal("reason"),
          summary: getVal("summary"),
        });
      });
      draft.findings = updated;
    }
  }

  function bindPipelineEvents() {
    const cid = stateStore.selectedChangeId;
    if (!cid) return;

    document.querySelectorAll("[data-open-artifact]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const filename = btn.getAttribute("data-open-artifact");
        if (filename) openArtifact(cid, filename, true);
      });
    });

    const verifChk = document.getElementById("chk-verif-det");
    if (verifChk) {
      verifChk.addEventListener("change", function () {
        stateStore.stepOptions.verifDeterministic = verifChk.checked;
      });
    }
    const secChk = document.getElementById("chk-sec-det");
    if (secChk) {
      secChk.addEventListener("change", function () {
        stateStore.stepOptions.secDeterministic = secChk.checked;
      });
    }
    const evidChk = document.getElementById("chk-evid-det");
    if (evidChk) {
      evidChk.addEventListener("change", function () {
        stateStore.stepOptions.evidDeterministic = evidChk.checked;
      });
    }
    const fixSecChk = document.getElementById("chk-fix-sec");
    if (fixSecChk) {
      fixSecChk.addEventListener("change", function () {
        stateStore.stepOptions.fixRerunSecurity = fixSecChk.checked;
      });
    }

    // Step 2: Intake
    const btnIntake = document.getElementById("btn-run-intake");
    if (btnIntake) {
      btnIntake.addEventListener("click", function () {
        executeStageAction(
          "IntakeAgent (" + cid + ")",
          "Analizando Change Request en modo read-only...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/intake", {
              method: "POST",
            });
          },
          "01-intake-report.md"
        );
      });
    }

    // Step 2 Detour: Product Owner Gate
    const formReq = document.getElementById("form-gate-requirements");
    if (formReq) {
      formReq.addEventListener("submit", function (ev) {
        ev.preventDefault();
        const fd = new FormData(formReq);
        const reason = String(fd.get("reason") || "").trim();
        if (!reason) {
          showErrorBanner(
            "Validación requerida",
            "El Product Owner debe ingresar una razón/política no vacía.",
            false
          );
          return;
        }
        executeStageAction(
          "Gate requirements — Product Owner (" + cid + ")",
          "Registrando human-requirements-decision.json...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/gates/requirements", {
              method: "POST",
              body: {
                decision: String(fd.get("decision") || "APPROVED"),
                reason: reason,
                recorded_by: String(fd.get("recorded_by") || "").trim(),
              },
            });
          },
          "human-requirements-decision.json"
        );
      });
    }

    // Step 3: Planner
    const btnPlanner = document.getElementById("btn-run-planner");
    if (btnPlanner) {
      btnPlanner.addEventListener("click", function () {
        executeStageAction(
          "PlannerAgent (" + cid + ")",
          "Generando 02-plan.md en modo read-only...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/planner", {
              method: "POST",
            });
          },
          "02-plan.md"
        );
      });
    }

    // Step 4: Tech Lead Plan Gate
    const formPlan = document.getElementById("form-gate-plan");
    if (formPlan) {
      formPlan.addEventListener("submit", function (ev) {
        ev.preventDefault();
        const fd = new FormData(formPlan);
        const reason = String(fd.get("reason") || "").trim();
        if (!reason) {
          showErrorBanner(
            "Validación requerida",
            "El Tech Lead debe registrar una justificación no vacía.",
            false
          );
          return;
        }
        executeStageAction(
          "Human Gate 1 — Tech Lead (" + cid + ")",
          "Registrando 03-human-plan-decision.json...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/gates/plan", {
              method: "POST",
              body: {
                decision: String(fd.get("decision") || "APPROVED"),
                reason: reason,
                recorded_by: String(fd.get("recorded_by") || "").trim(),
              },
            });
          },
          "03-human-plan-decision.json"
        );
      });
    }

    // Step 5: Coder
    const btnCoder = document.getElementById("btn-run-coder");
    if (btnCoder) {
      btnCoder.addEventListener("click", function () {
        executeStageAction(
          "CoderAgent (" + cid + ")",
          "Implementando plan aprobado en campusflow/ y tests/product/...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/coder", {
              method: "POST",
            });
          },
          "04-coder-report.md"
        );
      });
    }

    // Step 6: Verification
    const btnVerif = document.getElementById("btn-run-verification");
    if (btnVerif) {
      btnVerif.addEventListener("click", function () {
        const detOnly = Boolean(stateStore.stepOptions.verifDeterministic);
        executeStageAction(
          "Verification Gate (" + cid + ")",
          detOnly
            ? "Ejecutando pytest + ruff (modo deterministic_only)..."
            : "Ejecutando pytest + ruff + TestAnalystAgent...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/verification", {
              method: "POST",
              body: { deterministic_only: detOnly },
            });
          },
          "05-verification.txt"
        );
      });
    }

    // Step 7A: Independent Review
    const btnReview = document.getElementById("btn-run-review");
    if (btnReview) {
      btnReview.addEventListener("click", function () {
        executeStageAction(
          "ReviewerAgent (" + cid + ")",
          "Ejecutando revisión independiente en sesión aislada read-only...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/review", {
              method: "POST",
              body: { is_rereview: false },
            });
          },
          "06-review-report.md"
        );
      });
    }

    // Step 7B & Step 9: Security Gate
    function triggerSecurityRun() {
      const detOnly = Boolean(stateStore.stepOptions.secDeterministic);
      executeStageAction(
        "Security Gate (" + cid + ")",
        detOnly
          ? "Ejecutando Semgrep + pip-audit + Gitleaks (deterministic_only)..."
          : "Ejecutando Semgrep + pip-audit + Gitleaks + SecurityAgent...",
        function () {
          return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/security", {
            method: "POST",
            body: { deterministic_only: detOnly },
          });
        },
        "07-security-report.md"
      );
    }

    const btnSec = document.getElementById("btn-run-security");
    if (btnSec) btnSec.addEventListener("click", triggerSecurityRun);
    const btnRerunSec = document.getElementById("btn-rerun-sec-fix");
    if (btnRerunSec) btnRerunSec.addEventListener("click", triggerSecurityRun);

    // Step 8: Human Gate 2 — Review Triage dynamic form
    const triageList = document.getElementById("triage-findings-list");
    if (triageList) {
      triageList.addEventListener("input", syncDraftFromDom);
      triageList.addEventListener("change", function () {
        syncDraftFromDom();
        renderPipeline();
      });
      triageList.querySelectorAll("[data-remove-finding]").forEach(function (rmBtn) {
        rmBtn.addEventListener("click", function () {
          syncDraftFromDom();
          const idx = Number(rmBtn.getAttribute("data-remove-finding"));
          stateStore.triageDraftsByRun[cid].findings.splice(idx, 1);
          renderPipeline();
        });
      });
    }

    const chkClean = document.getElementById("chk-approve-clean");
    if (chkClean) {
      chkClean.addEventListener("change", syncDraftFromDom);
    }
    const byEl = document.getElementById("input-review-by");
    if (byEl) byEl.addEventListener("input", syncDraftFromDom);
    const reasonEl = document.getElementById("input-review-reason");
    if (reasonEl) reasonEl.addEventListener("input", syncDraftFromDom);

    const btnAddFinding = document.getElementById("btn-add-finding");
    if (btnAddFinding) {
      btnAddFinding.addEventListener("click", function () {
        syncDraftFromDom();
        const list = stateStore.triageDraftsByRun[cid].findings;
        const nextNum = String(list.length + 1).padStart(3, "0");
        list.push({
          finding_id: "REV-" + nextNum,
          source: "reviewer",
          severity: "MUST FIX",
          decision: "ACCEPTED",
          summary: "",
          reason: "",
        });
        stateStore.triageDraftsByRun[cid].approveClean = false;
        renderPipeline();
      });
    }

    const btnClearFindings = document.getElementById("btn-clear-findings");
    if (btnClearFindings) {
      btnClearFindings.addEventListener("click", function () {
        syncDraftFromDom();
        stateStore.triageDraftsByRun[cid].findings = [];
        stateStore.triageDraftsByRun[cid].approveClean = true;
        renderPipeline();
      });
    }

    const btnImportFindings = document.getElementById("btn-import-findings");
    if (btnImportFindings) {
      btnImportFindings.addEventListener("click", function () {
        syncDraftFromDom();
        const detected = stateStore.runDetail?.detected_findings || [];
        stateStore.triageDraftsByRun[cid].findings = detected.map(function (f) {
          return {
            finding_id: f.finding_id,
            source: f.source || "reviewer",
            severity: f.severity || "SHOULD FIX",
            decision: f.severity === "MUST FIX" ? "ACCEPTED" : "DEFERRED",
            summary: f.summary || "",
            reason: "",
          };
        });
        stateStore.triageDraftsByRun[cid].approveClean = detected.length === 0;
        renderPipeline();
      });
    }

    const formReview = document.getElementById("form-gate-review");
    if (formReview) {
      formReview.addEventListener("submit", function (ev) {
        ev.preventDefault();
        syncDraftFromDom();
        const draft = stateStore.triageDraftsByRun[cid];
        const overallReason = String(draft.overallReason || "").trim();
        if (!overallReason) {
          showErrorBanner(
            "Validación requerida",
            "El Human Reviewer debe escribir una razón global no vacía.",
            false
          );
          return;
        }
        if (!draft.findings.length && !draft.approveClean) {
          showErrorBanner(
            "Validación requerida",
            "Agrega al menos un finding para clasificar o marca 'Approve Clean'.",
            false
          );
          return;
        }
        executeStageAction(
          "Human Gate 2 — Human Reviewer (" + cid + ")",
          "Registrando 08-human-review-decisions.md y .json...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/review-decisions", {
              method: "POST",
              body: {
                approve_clean: Boolean(draft.approveClean),
                reason: overallReason,
                recorded_by: String(draft.recordedBy || "").trim(),
                findings: draft.findings,
              },
            });
          },
          "08-human-review-decisions.md"
        );
      });
    }

    // Step 9: Fix Cycle
    const btnFix = document.getElementById("btn-run-fix-cycle");
    if (btnFix) {
      btnFix.addEventListener("click", function () {
        const rerunSec = Boolean(stateStore.stepOptions.fixRerunSecurity);
        executeStageAction(
          "Fix Cycle 09 -> 10 -> 11 (" + cid + ")",
          "Ejecutando Coder fix + re-verificación determinista + re-review aislado...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/fix-cycle", {
              method: "POST",
              body: { rerun_security: rerunSec },
            });
          },
          "11-rereview.md"
        );
      });
    }

    // Step 10: Evidence Packaging
    const btnEvidence = document.getElementById("btn-run-evidence");
    if (btnEvidence) {
      btnEvidence.addEventListener("click", function () {
        const detOnly = Boolean(stateStore.stepOptions.evidDeterministic);
        executeStageAction(
          "Evidence Packaging (" + cid + ")",
          detOnly
            ? "Consolidando traceability.md y factory-run.json (deterministic_only)..."
            : "Consolidando evidencia + resumen de EvidenceAgent...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/evidence", {
              method: "POST",
              body: { deterministic_only: detOnly },
            });
          },
          "traceability.md"
        );
      });
    }

    // Step 11: Live Release Check + Release Decision
    const btnCheckRelease = document.getElementById("btn-check-release");
    if (btnCheckRelease) {
      btnCheckRelease.addEventListener("click", async function () {
        try {
          const check = await apiFetch(
            "/api/runs/" + encodeURIComponent(cid) + "/release-check"
          );
          stateStore.runDetail.release_readiness = check;
          renderPipeline();
          showToast(
            "Release Readiness (--check)",
            check.ready ? "READY (0 bloqueos)" : "NOT READY (" + check.blockers.length + " bloqueos)"
          );
        } catch (err) {
          showErrorBanner("Error en Release Check", err.message, false);
        }
      });
    }

    const formRelease = document.getElementById("form-gate-release");
    if (formRelease) {
      formRelease.addEventListener("submit", function (ev) {
        ev.preventDefault();
        const fd = new FormData(formRelease);
        const reason = String(fd.get("reason") || "").trim();
        if (!reason) {
          showErrorBanner(
            "Validación requerida",
            "El Release Manager debe proporcionar una razón no vacía.",
            false
          );
          return;
        }
        executeStageAction(
          "Human Gate 3 — Release Manager (" + cid + ")",
          "Validando readiness y registrando 12-release-decision.json...",
          function () {
            return apiFetch("/api/runs/" + encodeURIComponent(cid) + "/release", {
              method: "POST",
              body: {
                decision: String(fd.get("decision") || "APPROVED"),
                reason: reason,
                recorded_by: String(fd.get("recorded_by") || "").trim(),
              },
            });
          },
          "12-release-decision.json"
        );
      });
    }
  }

  /* -------------------- Tabs & Start Run Modal -------------------- */

  function activateInspectorTab(tabName) {
    document.querySelectorAll(".tabs-bar .tab-btn").forEach(function (btn) {
      const match = btn.getAttribute("data-tab") === tabName;
      btn.classList.toggle("active", match);
      btn.setAttribute("aria-selected", match ? "true" : "false");
    });
    ["artifacts", "timeline", "gitdiff"].forEach(function (pane) {
      const el = document.getElementById("tab-pane-" + pane);
      if (el) el.classList.toggle("hidden", pane !== tabName);
    });
    if (tabName === "gitdiff") {
      loadGitDiffPane();
    }
  }

  function suggestNextCrId() {
    const crs = stateStore.context?.change_requests || [];
    let maxNum = 5;
    crs.forEach(function (item) {
      const m = String(item.change_id || "").match(/^CR-(\d+)$/);
      if (m) {
        const n = Number(m[1]);
        if (n > maxNum) maxNum = n;
      }
    });
    return "CR-" + String(maxNum + 1).padStart(3, "0");
  }

  function buildCrTemplate(crId) {
    const cleanNum = crId.replace("-", "");
    return (
      "# " +
      crId +
      " — Nuevo Cambio Solicitado\n\n" +
      "## Goal\n" +
      "Describe de forma clara y verificable el comportamiento esperado en CampusFlow.\n\n" +
      "## Acceptance Criteria\n" +
      "- AC-" +
      cleanNum +
      ".1: Criterio verificable principal.\n" +
      "- AC-" +
      cleanNum +
      ".2: Caso negativo o de borde esperado.\n\n" +
      "## Constraints\n" +
      "Business rules remain in Service. Add deterministic tests. No external infrastructure."
    );
  }

  function openStartModal() {
    const modal = document.getElementById("start-run-modal");
    const select = document.getElementById("select-existing-cr");
    const hint = document.getElementById("existing-cr-hint");
    const submitBtn = document.getElementById("btn-submit-existing-cr");

    const crs = stateStore.context?.change_requests || [];
    const available = crs.filter(function (c) {
      return !c.has_run;
    });

    if (available.length) {
      select.innerHTML = available
        .map(function (c) {
          return (
            '<option value="' +
            escapeHtml(c.change_id) +
            '">' +
            escapeHtml(c.change_id + " — " + c.filename + " (" + c.title + ")") +
            "</option>"
          );
        })
        .join("");
      select.disabled = false;
      submitBtn.disabled = false;
      hint.textContent =
        available.length + " Change Request(s) sin run activo listos para inicializar.";
    } else {
      select.innerHTML =
        "<option value=''>Todos los CR actuales ya tienen run en runs/</option>";
      select.disabled = true;
      submitBtn.disabled = true;
      hint.textContent =
        "Todos los CR existentes (CR-001..CR-005) ya tienen run. Usa la pestaña 'Crear nuevo CR' para registrar un CR nuevo.";
    }

    const nextId = suggestNextCrId();
    const idInput = document.getElementById("input-new-cr-id");
    const contentInput = document.getElementById("input-new-cr-content");
    idInput.value = nextId;
    if (!contentInput.value.trim()) {
      contentInput.value = buildCrTemplate(nextId);
    }

    // If no existing CRs without run, default directly to the "Create new CR" tab
    switchModalTab(available.length ? "existing" : "create");
    modal.classList.remove("hidden");
  }

  function closeStartModal() {
    document.getElementById("start-run-modal").classList.add("hidden");
  }

  function switchModalTab(tab) {
    document.querySelectorAll(".modal-tab-btn").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-modal-tab") === tab);
    });
    document
      .getElementById("form-start-existing")
      .classList.toggle("hidden", tab !== "existing");
    document.getElementById("form-create-cr").classList.toggle("hidden", tab !== "create");
  }

  /* -------------------- Initialization -------------------- */

  function initGlobalListeners() {
    document.querySelectorAll(".tabs-bar .tab-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        activateInspectorTab(btn.getAttribute("data-tab"));
      });
    });

    document.getElementById("btn-header-diff").addEventListener("click", function () {
      activateInspectorTab("gitdiff");
    });
    document.getElementById("btn-sidebar-diff").addEventListener("click", function () {
      activateInspectorTab("gitdiff");
    });
    document.getElementById("btn-refresh-diff").addEventListener("click", function () {
      loadGitDiffPane();
    });

    document.getElementById("btn-refresh-all").addEventListener("click", function () {
      refreshWorkspace(stateStore.selectedChangeId);
    });

    document.getElementById("toggle-demo-guardrails").addEventListener("change", function (ev) {
      stateStore.demoGuardrails = ev.target.checked;
      renderPipeline();
    });

    document.getElementById("btn-toggle-raw").addEventListener("click", function () {
      stateStore.showRawArtifact = !stateStore.showRawArtifact;
      renderArtifactViewer();
    });

    document.getElementById("btn-dismiss-error").addEventListener("click", hideErrorBanner);
    document.getElementById("btn-dismiss-toast").addEventListener("click", function () {
      document.getElementById("toast-banner").classList.add("hidden");
    });
    document.getElementById("btn-retry-last").addEventListener("click", function () {
      if (stateStore.lastRetryAction) {
        const fn = stateStore.lastRetryAction;
        fn();
      }
    });

    // Modal listeners
    document.getElementById("btn-open-start-modal").addEventListener("click", openStartModal);
    document.getElementById("btn-close-modal").addEventListener("click", closeStartModal);
    document.querySelectorAll("[data-close-modal]").forEach(function (btn) {
      btn.addEventListener("click", closeStartModal);
    });
    document.querySelectorAll(".modal-tab-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        switchModalTab(btn.getAttribute("data-modal-tab"));
      });
    });

    document.getElementById("input-new-cr-id").addEventListener("change", function (ev) {
      const val = String(ev.target.value || "").trim().toUpperCase();
      if (/^CR-[A-Z0-9]+$/.test(val)) {
        ev.target.value = val;
      }
    });

    document
      .getElementById("form-start-existing")
      .addEventListener("submit", async function (ev) {
        ev.preventDefault();
        const cid = document.getElementById("select-existing-cr").value;
        if (!cid) return;
        closeStartModal();
        await executeStageAction(
          "Iniciar Run (" + cid + ")",
          "Congelando 00-change-request.md y creando factory-state.json...",
          async function () {
            const res = await apiFetch("/api/runs", {
              method: "POST",
              body: { change_id: cid },
            });
            stateStore.selectedChangeId = res.change_id;
            return res;
          },
          "00-change-request.md"
        );
      });

    document.getElementById("form-create-cr").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const cid = document.getElementById("input-new-cr-id").value.trim().toUpperCase();
      const slug = document.getElementById("input-new-cr-slug").value.trim().toLowerCase();
      const content = document.getElementById("input-new-cr-content").value.trim();
      const startNow = document.getElementById("input-new-cr-start").checked;

      closeStartModal();
      await executeStageAction(
        "Crear " + cid + "-" + slug + ".md",
        "Guardando Change Request e inicializando estado...",
        async function () {
          const res = await apiFetch("/api/change-requests", {
            method: "POST",
            body: {
              change_id: cid,
              slug: slug,
              content: content,
              start_run: startNow,
            },
          });
          if (res.run_started) {
            stateStore.selectedChangeId = res.change_id;
          }
          document.getElementById("input-new-cr-slug").value = "";
          document.getElementById("input-new-cr-content").value = "";
          return res;
        },
        "00-change-request.md"
      );
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initGlobalListeners();
    refreshWorkspace().catch(function (err) {
      showErrorBanner("Error al conectar con el backend local", err.message, false);
    });
  });
})();
