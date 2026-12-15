/* Parallel E-commerce Fraud & Duplicate Order Detection — Frontend Controller
   100% self-contained & offline-ready (custom inline SVG charts, zero external CDN dependencies). */

(function () {
  "use strict";

  const state = {
    hardware: null,
    selectedWorkers: 4,
    activeDataset: null,
    lastComparison: null,
    lastBenchmark: null,
    inspectorOffset: 0,
    inspectorLimit: 40,
    inspectorTotal: 0,
    currentPageItems: [],
  };

  const RULE_LABELS = {
    possible_duplicate: "Possible Duplicate",
    rapid_burst: "Rapid Burst",
    shared_identifier: "Shared Identifier",
    unusual_amount: "Unusual Amount",
  };

  const SERIES_COLORS = ["#14243e", "#0ea5a4", "#d97706", "#7c3aed", "#dc2626"];

  // ---------- Utility Helpers ----------
  const $ = (id) => document.getElementById(id);

  function esc(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtInt(n) {
    return Number(n || 0).toLocaleString();
  }

  function fmtMoney(n) {
    return "$" + Number(n || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function showToast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show" + (isError ? " error" : "");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => {
      el.className = "toast";
    }, 3600);
  }

  function setButtonLoading(btn, loading, loadingText) {
    if (loading) {
      btn.dataset.origHtml = btn.innerHTML;
      btn.disabled = true;
      btn.innerHTML = `<span class="spinner"></span> ${esc(loadingText)}`;
    } else {
      btn.disabled = false;
      if (btn.dataset.origHtml) btn.innerHTML = btn.dataset.origHtml;
    }
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  function priorityBadge(priority) {
    if (priority === "high") return `<span class="badge badge-high">High Priority</span>`;
    if (priority === "review") return `<span class="badge badge-review">Review</span>`;
    return `<span class="badge badge-low">Low Priority</span>`;
  }

  function ruleTags(indicators) {
    return (indicators || [])
      .map((ind) => `<span class="rule-tag rule-${esc(ind)}">${esc(RULE_LABELS[ind] || ind)}</span>`)
      .join("");
  }

  function readRuleConfig(hashOverride = null) {
    return {
      duplicate_window_seconds: parseInt($("cfg-dup-win").value, 10) || 120,
      duplicate_points: parseInt($("cfg-dup-pts").value, 10) || 40,
      burst_window_seconds: parseInt($("cfg-burst-win").value, 10) || 600,
      burst_min_orders: parseInt($("cfg-burst-min").value, 10) || 3,
      burst_points: parseInt($("cfg-burst-pts").value, 10) || 25,
      shared_min_customers: parseInt($("cfg-shared-min").value, 10) || 2,
      shared_identifier_points: parseInt($("cfg-shared-pts").value, 10) || 20,
      check_shared_device: $("cfg-chk-dev").checked,
      check_shared_ip: $("cfg-chk-ip").checked,
      check_shared_address: $("cfg-chk-addr").checked,
      amount_threshold: parseFloat($("cfg-amt-thresh").value) || 1500.0,
      use_statistical_outlier: $("cfg-use-stat").checked,
      outlier_z_score: parseFloat($("cfg-zscore").value) || 2.5,
      unusual_amount_points: parseInt($("cfg-amt-pts").value, 10) || 15,
      high_priority_threshold: parseInt($("cfg-hi-thresh").value, 10) || 50,
      review_priority_threshold: parseInt($("cfg-rev-thresh").value, 10) || 25,
      hash_iterations: hashOverride !== null ? hashOverride : (parseInt($("cfg-hash-iters").value, 10) || 1),
    };
  }

  // ---------- Tab Navigation ----------
  function switchTab(tabName) {
    document.querySelectorAll(".nav-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
    if (tabName === "history") loadHistory();
    if (tabName === "inspector" && state.lastComparison) fetchFlaggedPage();
  }

  // ---------- System Initialization ----------
  async function initSystem() {
    try {
      const info = await apiJson("/api/system-info");
      state.hardware = info.hardware;
      $("hw-pill").innerHTML = `<span class="pill-dot"></span> ${info.hardware.cpu_count} CPU Cores &bull; Python ${esc(info.hardware.python_version)} &bull; ${esc(info.hardware.multiprocessing_start_method)}`;

      // Render Worker Process selector chips (2, 4, 8, ... up to CPU count)
      const chipsWrap = $("worker-chips");
      const workerOpts = info.hardware.recommended_workers.filter((w) => w >= 2);
      if (workerOpts.length === 0) workerOpts.push(2);
      state.selectedWorkers = workerOpts.includes(4) ? 4 : workerOpts[workerOpts.length - 1];

      chipsWrap.innerHTML = workerOpts
        .map(
          (w) =>
            `<button type="button" class="worker-chip ${w === state.selectedWorkers ? "active" : ""}" data-workers="${w}">${w} Workers</button>`
        )
        .join("");

      chipsWrap.querySelectorAll(".worker-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.selectedWorkers = parseInt(btn.dataset.workers, 10);
          chipsWrap.querySelectorAll(".worker-chip").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
        });
      });

      // Populate team table in Tab 4
      $("team-tbody").innerHTML = info.team.members
        .map((m) => `<tr><td><strong>${esc(m.name)}</strong></td><td class="mono">${esc(m.student_id)}</td></tr>`)
        .join("");

      // Populate benchmark default worker counts up to CPU count
      $("bench-workers").value = workerOpts.join(", ");

      // Auto-generate a clean initial dataset on first open if none loaded so user can run immediately
      if (info.active_dataset && info.active_dataset.loaded) {
        updateDatasetPill(info.active_dataset.name, info.active_dataset.row_count);
      } else {
        await generateSynthetic(true);
      }
    } catch (err) {
      showToast("Failed to connect to backend: " + err.message, true);
    }
  }

  function updateDatasetPill(name, rowCount) {
    $("dataset-pill").textContent = `${fmtInt(rowCount)} orders (${name})`;
  }

  // ---------- Dataset Generation & CSV Upload ----------
  function renderDatasetLoaded(data) {
    state.activeDataset = data;
    updateDatasetPill(data.dataset_name, data.row_count);
    $("btn-download-csv").style.display = "inline-flex";
    $("btn-toggle-preview").style.display = "inline-flex";

    const val = data.validation;
    let html = `
      <div style="display:flex; gap:14px; flex-wrap:wrap; align-items:center;">
        <span class="badge badge-clean">Validated</span>
        <span><strong>${fmtInt(val.valid_rows)}</strong> valid orders</span>
        <span><strong>${fmtInt(val.dropped_rows)}</strong> blank/dropped</span>
        <span>Labels: <strong>${val.has_synthetic_labels ? "Included (Precision/Recall enabled)" : "Not present"}</strong></span>
      </div>
    `;

    if (data.planted_counts) {
      const pc = data.planted_counts;
      html += `
        <div style="margin-top:8px; display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
          <span style="color:var(--text-muted); font-weight:600;">Planted cases:</span>
          <span class="rule-tag rule-possible_duplicate">Duplicates: ${fmtInt(pc.possible_duplicate)}</span>
          <span class="rule-tag rule-rapid_burst">Rapid Bursts: ${fmtInt(pc.rapid_burst)}</span>
          <span class="rule-tag rule-shared_identifier">Shared IDs: ${fmtInt(pc.shared_identifier)}</span>
          <span class="rule-tag rule-unusual_amount">Unusual Amt: ${fmtInt(pc.unusual_amount)}</span>
          <span class="badge badge-high">Combined High-Risk: ${fmtInt(pc.combined_high_risk)}</span>
        </div>
      `;
    }

    if (val.warnings && val.warnings.length) {
      html += `<div style="margin-top:6px; color:#b45309;">${val.warnings.map(esc).join(" | ")}</div>`;
    }

    const box = $("dataset-summary-box");
    box.innerHTML = html;
    box.style.display = "block";

    // Render preview table
    if (data.preview && data.preview.length) {
      const cols = Object.keys(data.preview[0]);
      const thead = `<thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead>`;
      const tbody = `<tbody>${data.preview
        .map((r) => `<tr>${cols.map((c) => `<td class="mono">${esc(r[c])}</td>`).join("")}</tr>`)
        .join("")}</tbody>`;
      $("dataset-preview-table").innerHTML = thead + tbody;
    }
  }

  async function generateSynthetic(silent = false) {
    const btn = $("btn-generate");
    setButtonLoading(btn, true, "Generating...");
    try {
      const payload = {
        num_orders: parseInt($("gen-orders").value, 10) || 30000,
        anomaly_ratio: (parseFloat($("gen-ratio").value) || 6) / 100.0,
        seed: parseInt($("gen-seed").value, 10) || 42,
        shuffle_cross_partition: $("gen-shuffle").checked,
      };
      const data = await apiJson("/api/dataset/generate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      renderDatasetLoaded(data);
      if (!silent) showToast(`Generated ${fmtInt(data.row_count)} synthetic orders.`);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  async function uploadCsvFile(file) {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    try {
      showToast(`Validating ${file.name}...`);
      const data = await apiJson("/api/dataset/upload", { method: "POST", body: form });
      renderDatasetLoaded(data);
      showToast(`Loaded ${fmtInt(data.row_count)} valid orders from ${file.name}.`);
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ---------- Run Analysis (Sequential vs Parallel) ----------
  async function runAnalysis() {
    const btn = $("btn-run-analysis");
    setButtonLoading(btn, true, `Running Sequential + ${state.selectedWorkers}-Worker Parallel...`);
    try {
      const payload = {
        workers: state.selectedWorkers,
        warm_pool: $("pool-mode").value === "warm",
        config: readRuleConfig(),
      };
      const data = await apiJson("/api/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.lastComparison = data;
      renderComparisonResults(data);
      $("flagged-tab-count").textContent = fmtInt(data.parallel.flagged_count);
      showToast(`Analysis complete — Speedup: ${data.metrics.speedup}x (100% Equivalence: ${data.validation.exact_match ? "PASS" : "CHECK"})`);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function renderComparisonResults(data) {
    const m = data.metrics;
    const seq = data.sequential;
    const par = data.parallel;
    const val = data.validation;
    const cross = val.cross_partition_catches || {};

    $("analysis-results").style.display = "block";

    // 1) Step 4 Equivalence Verification Banner
    const vb = $("verify-banner");
    vb.className = "verify-banner " + (val.exact_match ? "pass" : "fail");
    vb.innerHTML = `
      <div>
        <div class="verify-title">
          ${val.exact_match ? "&#10004; Step 4 Correctness Verified: 100% Exact Match (Sequential &equiv; Parallel)" : "&#9888; Discrepancy Detected"}
        </div>
        <div style="font-size:12.5px; margin-top:3px;">
          Sequential flagged <strong>${fmtInt(val.sequential_flagged_count)}</strong> orders &amp; Parallel (${m.workers} workers) flagged <strong>${fmtInt(val.parallel_flagged_count)}</strong> identical orders with <strong>${val.score_mismatches}</strong> score diffs and <strong>${val.indicator_mismatches}</strong> indicator diffs.
        </div>
      </div>
      <div class="verify-stats">
        <span>Cross-Partition Catches &rarr;</span>
        <span>Duplicates: <strong>${fmtInt(cross.duplicate_groups)}</strong></span>
        <span>Bursts: <strong>${fmtInt(cross.burst_customers)}</strong></span>
        <span>Shared IDs: <strong>${fmtInt(cross.shared_identifiers)}</strong></span>
      </div>
    `;

    // 2) KPI Cards
    const speedTone = m.speedup >= 1.0 ? "green" : "amber";
    const speedSub =
      m.speedup >= 1.0
        ? `Saved ${m.time_saved_pct}% runtime (${m.t_seq_sec}s &rarr; ${m.t_par_sec}s)`
        : `Overhead dominated (${m.t_seq_sec}s &rarr; ${m.t_par_sec}s; try larger N or Warm Pool)`;

    $("kpi-row").innerHTML = `
      <div class="kpi-card ${speedTone}">
        <div class="kpi-label">Parallel Speedup (S = T<sub>seq</sub> / T<sub>par</sub>)</div>
        <div class="kpi-value">${m.speedup.toFixed(2)}x</div>
        <div class="kpi-sub">${speedSub}</div>
      </div>
      <div class="kpi-card navy">
        <div class="kpi-label">Parallel Efficiency (E = S / P)</div>
        <div class="kpi-value">${m.efficiency_pct.toFixed(1)}%</div>
        <div class="kpi-sub">Using ${m.workers} of ${data.hardware_cpus} available CPU cores</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Parallel Throughput</div>
        <div class="kpi-value">${fmtInt(Math.round(m.par_throughput_rps))} <span style="font-size:13px;font-weight:600;color:var(--text-muted)">rec/s</span></div>
        <div class="kpi-sub">Sequential baseline: ${fmtInt(Math.round(m.seq_throughput_rps))} rec/s</div>
      </div>
      <div class="kpi-card red">
        <div class="kpi-label">Flagged Review Queue</div>
        <div class="kpi-value">${fmtInt(par.flagged_count)}</div>
        <div class="kpi-sub">
          <strong style="color:var(--red-600)">${fmtInt(par.priority_counts.high)} High</strong> &bull;
          <strong style="color:var(--amber-600)">${fmtInt(par.priority_counts.review)} Review</strong> &bull;
          ${fmtInt(par.priority_counts.low_flagged)} Low
        </div>
      </div>
    `;

    // 3) Two-Stage Pipeline Visualizer
    const avgChunk = Math.round(par.total_records / m.workers);
    $("pipeline-flow").innerHTML = `
      <div class="pipe-box">
        <div>
          <div class="pipe-step-tag">Input &amp; Loader</div>
          <div class="pipe-title">Order Dataset</div>
          <div class="pipe-meta">${esc(data.dataset_name || "Active CSV")}</div>
        </div>
        <div class="pipe-metric"><span>Valid Records</span><span>${fmtInt(par.total_records)}</span></div>
      </div>
      <div class="pipeline-arrow">&rarr;</div>
      <div class="pipe-box">
        <div>
          <div class="pipe-step-tag">Partitioner</div>
          <div class="pipe-title">${m.workers} Balanced Chunks</div>
          <div class="pipe-meta">~${fmtInt(avgChunk)} orders / worker</div>
        </div>
        <div class="pipe-metric"><span>Split Time</span><span>${(par.partition_time_sec * 1000).toFixed(1)} ms</span></div>
      </div>
      <div class="pipeline-arrow">&rarr;</div>
      <div class="pipe-box stage1">
        <div>
          <div class="pipe-step-tag">Stage 1 &bull; Parallel Map</div>
          <div class="pipe-title">ProcessPoolExecutor (${m.workers} Procs)</div>
          <div class="pipe-meta">Independent parsing, SHA-256 fingerprinting &amp; compact binary buffer packing</div>
        </div>
        <div class="pipe-metric"><span>Stage 1 Wall</span><span>${par.stage1_time_sec.toFixed(3)} s</span></div>
      </div>
      <div class="pipeline-arrow">&rarr;</div>
      <div class="pipe-box stage2">
        <div>
          <div class="pipe-step-tag">Stage 2 &bull; Global Reduce</div>
          <div class="pipe-title">Merge &amp; Cross-Partition Scoring</div>
          <div class="pipe-meta">Global mean/std, duplicate pairs, bursts &amp; shared IDs across all chunks</div>
        </div>
        <div class="pipe-metric"><span>Stage 2 Wall</span><span>${par.stage2_time_sec.toFixed(3)} s</span></div>
      </div>
    `;

    // 4) Per-Worker OS Process Telemetry Cards
    const maxCompute = Math.max(...par.worker_telemetry.map((w) => w.compute_time_ms), 1);
    $("worker-grid").innerHTML = par.worker_telemetry
      .map((w) => {
        const pct = Math.max(8, Math.round((w.compute_time_ms / maxCompute) * 100));
        return `
          <div class="worker-card">
            <div class="worker-card-head">
              <span>Worker #${w.partition_id + 1}</span>
              <span class="pid-badge">PID ${w.worker_pid}</span>
            </div>
            <div style="color:var(--text-secondary);">Chunk: <strong>${fmtInt(w.records_processed)}</strong> rows</div>
            <div style="color:var(--text-secondary);">Compute: <strong>${w.compute_time_ms.toFixed(1)} ms</strong></div>
            <div class="worker-bar-track"><div class="worker-bar-fill" style="width:${pct}%"></div></div>
          </div>
        `;
      })
      .join("");

    // 5) Timing Breakdown Comparison Bars
    const maxT = Math.max(seq.total_time_sec, par.total_time_sec, 0.001);
    const parWorkerMax = Math.max(...par.worker_telemetry.map((w) => w.compute_time_ms / 1000.0), 0);
    const parIpc = Math.max(0, par.stage1_time_sec - parWorkerMax);

    function barRow(label, total, partS, s1Compute, ipcS, s2S) {
      const wPart = (partS / maxT) * 100;
      const wS1 = (s1Compute / maxT) * 100;
      const wIpc = (ipcS / maxT) * 100;
      const wS2 = (s2S / maxT) * 100;
      return `
        <div class="timing-row">
          <div class="timing-label">
            <span>${label}</span>
            <span class="mono">${total.toFixed(4)} s</span>
          </div>
          <div class="stacked-bar">
            <div class="seg-part" style="width:${wPart.toFixed(2)}%" title="Partitioning: ${(partS * 1000).toFixed(1)}ms"></div>
            <div class="seg-s1" style="width:${wS1.toFixed(2)}%" title="Stage 1 Compute: ${s1Compute.toFixed(3)}s"></div>
            <div class="seg-ipc" style="width:${wIpc.toFixed(2)}%" title="Spawn/IPC Overhead: ${ipcS.toFixed(3)}s"></div>
            <div class="seg-s2" style="width:${wS2.toFixed(2)}%" title="Stage 2 Global Merge: ${s2S.toFixed(3)}s"></div>
          </div>
        </div>
      `;
    }

    $("timing-breakdown").innerHTML = `
      ${barRow("Sequential Baseline (1 Process)", seq.total_time_sec, seq.partition_time_sec, seq.stage1_time_sec, 0, seq.stage2_time_sec)}
      ${barRow(`Parallel (${m.workers} Workers, ${par.warm_pool ? "Warm Pool" : "Cold Spawn"})`, par.total_time_sec, par.partition_time_sec, parWorkerMax, parIpc, par.stage2_time_sec)}
      <div class="chart-legend" style="margin-top:12px;">
        <span class="legend-item"><span class="legend-swatch seg-part"></span> Partitioning</span>
        <span class="legend-item"><span class="legend-swatch seg-s1"></span> Stage 1 Worker Compute</span>
        <span class="legend-item"><span class="legend-swatch seg-ipc"></span> Spawn / IPC Overhead (${parIpc.toFixed(3)}s)</span>
        <span class="legend-item"><span class="legend-swatch seg-s2"></span> Stage 2 Global Aggregation (${par.stage2_time_sec.toFixed(3)}s)</span>
      </div>
      <div style="margin-top:14px; font-size:12.5px; color:var(--text-secondary); background:var(--bg-subtle); padding:10px 12px; border-radius:8px; border:1px solid var(--border);">
        <strong>Dataset Amount Stats (Exact Integer-Cent Global Reduce):</strong>
        Mean = <strong>${fmtMoney(par.dataset_stats.mean_amount)}</strong> &bull;
        Std (&sigma;) = <strong>${fmtMoney(par.dataset_stats.std_amount)}</strong> &bull;
        Outlier Boundary = <strong>${fmtMoney(par.dataset_stats.outlier_boundary)}</strong>
      </div>
    `;

    // 6) Indicator Counts & Synthetic Precision/Recall
    const ic = par.indicator_counts;
    const q = par.detection_quality;
    let iqHtml = `
      <div class="grid-2" style="gap:10px; margin-bottom:14px;">
        <div style="padding:10px 12px; border-radius:8px; background:#fef2f2; border:1px solid #fecaca;">
          <div style="font-size:11.5px;font-weight:700;color:#991b1b;">Possible Duplicates (+${data.config.duplicate_points})</div>
          <div style="font-size:20px;font-weight:800;color:#7f1d1d;">${fmtInt(ic.possible_duplicate)}</div>
        </div>
        <div style="padding:10px 12px; border-radius:8px; background:#fffbeb; border:1px solid #fde68a;">
          <div style="font-size:11.5px;font-weight:700;color:#92400e;">Rapid Order Bursts (+${data.config.burst_points})</div>
          <div style="font-size:20px;font-weight:800;color:#78350f;">${fmtInt(ic.rapid_burst)}</div>
        </div>
        <div style="padding:10px 12px; border-radius:8px; background:#f5f3ff; border:1px solid #ddd6fe;">
          <div style="font-size:11.5px;font-weight:700;color:#5b21b6;">Shared Identifiers (+${data.config.shared_identifier_points})</div>
          <div style="font-size:20px;font-weight:800;color:#4c1d95;">${fmtInt(ic.shared_identifier)}</div>
        </div>
        <div style="padding:10px 12px; border-radius:8px; background:#eff6ff; border:1px solid #bfdbfe;">
          <div style="font-size:11.5px;font-weight:700;color:#1e40af;">Unusual Amounts (+${data.config.unusual_amount_points})</div>
          <div style="font-size:20px;font-weight:800;color:#1e3a8a;">${fmtInt(ic.unusual_amount)}</div>
        </div>
      </div>
    `;

    if (q) {
      iqHtml += `
        <div style="padding:12px 14px; border-radius:8px; background:#ecfdf5; border:1px solid #a7f3d0;">
          <div style="font-size:12px; font-weight:800; color:#065f46; text-transform:uppercase; margin-bottom:6px;">
            Planted Synthetic Ground-Truth Evaluation (Section 11)
          </div>
          <div style="display:flex; gap:18px; flex-wrap:wrap; font-size:13px; color:#064e3b;">
            <span>Precision: <strong>${q.precision}%</strong></span>
            <span>Recall: <strong>${q.recall}%</strong></span>
            <span>F1-Score: <strong>${q.f1_score}%</strong></span>
            <span class="mono">TP=${fmtInt(q.tp)} FP=${fmtInt(q.fp)} FN=${fmtInt(q.fn)}</span>
          </div>
        </div>
      `;
    } else {
      iqHtml += `<div style="font-size:12.5px; color:var(--text-muted);">No <span class="mono">synthetic_label</span> column in dataset — ground-truth precision/recall is N/A.</div>`;
    }
    $("indicator-quality-box").innerHTML = iqHtml;

    // 7) Top Flagged Orders Preview (top 12)
    const topOrders = (par.flagged_orders || []).slice(0, 12);
    const tbody = $("top-flagged-tbody");
    if (!topOrders.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-state">No orders matched the configured thresholds.</td></tr>`;
    } else {
      tbody.innerHTML = topOrders
        .map(
          (o, i) => `
          <tr class="clickable" data-top-idx="${i}">
            <td class="mono"><strong>${esc(o.order_id)}</strong></td>
            <td class="mono">${esc(o.customer_id)}</td>
            <td class="mono">${fmtMoney(o.amount)}</td>
            <td><strong>${o.risk_score}</strong></td>
            <td>${priorityBadge(o.priority)}</td>
            <td>${ruleTags(o.indicators)}</td>
            <td class="mono">P${o.partition_id + 1}</td>
            <td style="font-size:12px; color:var(--text-secondary); max-width:300px;">${esc(o.reasons[0] || "")}</td>
          </tr>
        `
        )
        .join("");

      tbody.querySelectorAll("tr.clickable").forEach((tr) => {
        tr.addEventListener("click", () => {
          const item = topOrders[parseInt(tr.dataset.topIdx, 10)];
          openOrderModal(item);
        });
      });
    }

    // Reset inspector pagination for Tab 3
    state.inspectorOffset = 0;
  }

  // ---------- Forensic Order Detail Modal ----------
  function openOrderModal(o) {
    $("modal-order-title").textContent = `Order ${o.order_id} — Risk Score ${o.risk_score}`;
    $("modal-order-sub").textContent = `Customer ${o.customer_id} • Product ${o.product_id} • ${o.order_timestamp}`;
    $("modal-order-body").innerHTML = `
      <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:14px;">
        ${priorityBadge(o.priority)}
        ${ruleTags(o.indicators)}
        ${o.synthetic_label ? `<span class="badge badge-low">Planted Label: ${esc(o.synthetic_label)}</span>` : ""}
      </div>

      <div style="font-size:12.5px; font-weight:700; color:var(--navy-900); margin-bottom:6px;">
        Transparent Rule Attribution
      </div>
      <ul class="insight-list" style="margin-bottom:16px;">
        ${o.reasons.map((r) => `<li>${esc(r)}</li>`).join("")}
      </ul>

      <div style="font-size:12.5px; font-weight:700; color:var(--navy-900); margin-bottom:6px;">
        Privacy-Safe Metadata &amp; Parallel Provenance
      </div>
      <div class="table-wrap">
        <table>
          <tbody>
            <tr><td><strong>Order Amount</strong></td><td class="mono">${fmtMoney(o.amount)}</td></tr>
            <tr><td><strong>SHA-256 Duplicate Fingerprint</strong></td><td class="mono">${esc(o.fingerprint)}</td></tr>
            <tr><td><strong>Device Hash</strong></td><td class="mono">${esc(o.device_id_hash || "—")}</td></tr>
            <tr><td><strong>IP Hash</strong></td><td class="mono">${esc(o.ip_hash || "—")}</td></tr>
            <tr><td><strong>Address Hash</strong></td><td class="mono">${esc(o.address_hash || "—")}</td></tr>
            <tr><td><strong>Processed in Stage 1 Partition</strong></td><td class="mono">Worker Partition #${o.partition_id + 1}</td></tr>
          </tbody>
        </table>
      </div>
      <p style="font-size:11.5px; color:var(--text-muted); margin-top:12px;">
        Note: A flagged order is an investigation lead for human review, not an automated payment decline or definitive fraud verdict.
      </p>
    `;
    $("order-modal").classList.add("open");
  }

  // ---------- Flagged Orders Inspector (Tab 3) ----------
  async function fetchFlaggedPage() {
    const params = new URLSearchParams({
      priority: $("flt-priority").value,
      indicator: $("flt-indicator").value,
      search: $("flt-search").value.trim(),
      limit: String(state.inspectorLimit),
      offset: String(state.inspectorOffset),
    });
    try {
      const data = await apiJson(`/api/flagged?${params.toString()}`);
      state.inspectorTotal = data.total;
      state.currentPageItems = data.items;

      const start = data.total === 0 ? 0 : data.offset + 1;
      const end = Math.min(data.offset + data.items.length, data.total);
      $("inspector-count-label").textContent = `Showing ${fmtInt(start)}–${fmtInt(end)} of ${fmtInt(data.total)} matching flagged orders (click any row for details).`;

      const pageNum = Math.floor(data.offset / data.limit) + 1;
      const totalPages = Math.max(1, Math.ceil(data.total / data.limit));
      $("page-label").textContent = `Page ${pageNum} / ${totalPages}`;
      $("btn-prev-page").disabled = data.offset <= 0;
      $("btn-next-page").disabled = data.offset + data.limit >= data.total;

      const tbody = $("inspector-tbody");
      if (!data.items.length) {
        tbody.innerHTML = `<tr><td colspan="10" class="empty-state">No flagged orders match the current filter.</td></tr>`;
        return;
      }

      tbody.innerHTML = data.items
        .map(
          (o, idx) => `
          <tr class="clickable" data-insp-idx="${idx}">
            <td class="mono"><strong>${esc(o.order_id)}</strong></td>
            <td class="mono">${esc(o.customer_id)}</td>
            <td class="mono">${esc(o.product_id)}</td>
            <td class="mono">${esc(o.order_timestamp)}</td>
            <td class="mono">${fmtMoney(o.amount)}</td>
            <td><strong>${o.risk_score}</strong></td>
            <td>${priorityBadge(o.priority)}</td>
            <td>${ruleTags(o.indicators)}</td>
            <td class="mono">P${o.partition_id + 1}</td>
            <td class="mono">${esc(o.synthetic_label || "—")}</td>
          </tr>
        `
        )
        .join("");

      tbody.querySelectorAll("tr.clickable").forEach((tr) => {
        tr.addEventListener("click", () => {
          openOrderModal(state.currentPageItems[parseInt(tr.dataset.inspIdx, 10)]);
        });
      });
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ---------- Benchmark Lab (Tab 2) & Offline SVG Charts ----------
  async function runBenchmark() {
    const btn = $("btn-run-benchmark");
    const sizes = $("bench-sizes")
      .value.split(",")
      .map((s) => parseInt(s.trim(), 10))
      .filter((n) => !isNaN(n) && n >= 500);
    const workers = $("bench-workers")
      .value.split(",")
      .map((s) => parseInt(s.trim(), 10))
      .filter((n) => !isNaN(n) && n >= 2);

    if (!sizes.length) return showToast("Enter at least one valid dataset size (>= 500).", true);
    if (!workers.length) return showToast("Enter at least one parallel worker count (>= 2).", true);

    setButtonLoading(btn, true, "Running Multi-Worker Benchmarks...");
    try {
      const hashIters = parseInt($("bench-hash-iters").value, 10) || 1;
      const payload = {
        dataset_sizes: sizes,
        worker_counts: workers,
        repeats: parseInt($("bench-repeats").value, 10) || 2,
        warm_pool: $("bench-pool-mode").value === "warm",
        config: readRuleConfig(hashIters),
      };
      const data = await apiJson("/api/benchmark", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.lastBenchmark = data;
      renderBenchmarkResults(data);
      showToast("Benchmark suite finished and saved to SQLite!");
    } catch (err) {
      showToast(err.message, true);
    } finally {
      setButtonLoading(btn, false);
    }
  }

  function renderBenchmarkResults(data) {
    $("benchmark-results").style.display = "block";
    $("btn-export-bench").style.display = "inline-flex";

    const eqBadge = $("bench-equiv-badge");
    eqBadge.className = "badge " + (data.all_exact_matches ? "badge-clean" : "badge-high");
    eqBadge.textContent = data.all_exact_matches
      ? "100% Exact Match Verified Across All Runs"
      : "Equivalence Warning";

    $("bench-insights").innerHTML = (data.insights || []).map((i) => `<li>${esc(i)}</li>`).join("");

    // Render 4 Offline SVG Charts
    renderMultiLineChart("chart-runtime", data, "avg_time_sec", "Seconds (s)", false, (v) => v.toFixed(2) + "s");
    renderMultiLineChart("chart-speedup", data, "speedup", "Speedup (x)", true, (v) => v.toFixed(2) + "x");
    renderMultiLineChart("chart-efficiency", data, "efficiency_pct", "Efficiency (%)", false, (v) => v.toFixed(0) + "%");
    renderMultiLineChart("chart-throughput", data, "throughput_rps", "Records / sec", false, (v) => fmtInt(Math.round(v)));

    // Render Detailed Table
    $("bench-tbody").innerHTML = data.results
      .map(
        (r) => `
        <tr>
          <td class="mono"><strong>${fmtInt(r.dataset_size)}</strong></td>
          <td class="mono">${r.workers}</td>
          <td>${esc(r.mode)}</td>
          <td class="mono"><strong>${r.avg_time_sec.toFixed(4)}</strong></td>
          <td class="mono">${r.avg_stage1_sec.toFixed(4)}</td>
          <td class="mono">${r.avg_stage2_sec.toFixed(4)}</td>
          <td class="mono"><strong style="color:${r.speedup >= 1.0 ? "var(--green-600)" : "var(--amber-600)"}">${r.speedup.toFixed(2)}x</strong></td>
          <td class="mono">${r.efficiency_pct.toFixed(1)}%</td>
          <td class="mono">${fmtInt(Math.round(r.throughput_rps))}</td>
          <td>${r.exact_match ? '<span class="badge badge-clean">Match</span>' : '<span class="badge badge-high">Diff</span>'}</td>
        </tr>
      `
      )
      .join("");
  }

  /**
   * Crisp, self-contained inline SVG multi-series line chart (100% offline-ready).
   * X-axis: Worker counts (1, 2, 4, 8...)
   * Series: One curve per dataset size
   */
  function renderMultiLineChart(containerId, benchData, metricKey, yAxisLabel, showIdealLinear, valFmt) {
    const container = $(containerId);
    const workers = benchData.worker_counts;
    const sizes = benchData.dataset_sizes;
    const rows = benchData.results;

    const W = 560;
    const H = 265;
    const pad = { top: 20, right: 26, bottom: 42, left: 64 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    // Collect values per series
    const series = sizes.map((sz, idx) => {
      const pts = workers.map((w) => {
        const match = rows.find((r) => r.dataset_size === sz && r.workers === w);
        return { x: w, y: match ? Number(match[metricKey]) : 0 };
      });
      return {
        label: `${fmtInt(sz)} orders`,
        color: SERIES_COLORS[idx % SERIES_COLORS.length],
        pts,
      };
    });

    let maxY = 0;
    series.forEach((s) => s.pts.forEach((p) => { if (p.y > maxY) maxY = p.y; }));
    if (showIdealLinear) {
      // Keep ideal line visible without squishing real curves too flat
      const maxW = Math.max(...workers);
      maxY = Math.max(maxY * 1.15, Math.min(maxW, Math.max(maxY * 1.6, 2.5)));
    } else {
      maxY = maxY > 0 ? maxY * 1.15 : 1;
    }

    const xPos = (idx) =>
      workers.length === 1 ? pad.left + plotW / 2 : pad.left + (idx / (workers.length - 1)) * plotW;
    const yPos = (val) => pad.top + plotH - Math.min(val / maxY, 1.05) * plotH;

    let svg = `<svg class="chart-svg" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">`;

    // Gridlines & Y ticks (5 steps)
    for (let i = 0; i <= 4; i++) {
      const frac = i / 4;
      const val = maxY * frac;
      const y = pad.top + plotH - frac * plotH;
      svg += `<line x1="${pad.left}" y1="${y.toFixed(1)}" x2="${W - pad.right}" y2="${y.toFixed(1)}" stroke="#e2e8f0" stroke-width="1" />`;
      const tickLabel = metricKey === "throughput_rps" ? (val >= 1000 ? (val / 1000).toFixed(0) + "k" : val.toFixed(0)) : val.toFixed(val < 10 ? 1 : 0);
      svg += `<text x="${pad.left - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="#64748b">${tickLabel}</text>`;
    }

    // Axes
    svg += `<line x1="${pad.left}" y1="${pad.top}" x2="${pad.left}" y2="${pad.top + plotH}" stroke="#94a3b8" stroke-width="1.2" />`;
    svg += `<line x1="${pad.left}" y1="${pad.top + plotH}" x2="${W - pad.right}" y2="${pad.top + plotH}" stroke="#94a3b8" stroke-width="1.2" />`;

    // Y axis title
    svg += `<text x="15" y="${pad.top + plotH / 2}" transform="rotate(-90 15 ${pad.top + plotH / 2})" text-anchor="middle" font-size="11" font-weight="600" fill="#475569">${esc(yAxisLabel)}</text>`;

    // X axis ticks & label
    workers.forEach((w, idx) => {
      const x = xPos(idx);
      svg += `<text x="${x.toFixed(1)}" y="${pad.top + plotH + 18}" text-anchor="middle" font-size="11.5" font-weight="600" fill="#334155">${w === 1 ? "1 (Seq)" : w + "w"}</text>`;
    });
    svg += `<text x="${pad.left + plotW / 2}" y="${H - 6}" text-anchor="middle" font-size="11" font-weight="600" fill="#475569">Worker Processes (P)</text>`;

    // Ideal linear speedup reference line (S = P)
    if (showIdealLinear) {
      const idealPts = workers
        .map((w, idx) => {
          const clampedY = Math.min(w, maxY);
          return `${xPos(idx).toFixed(1)},${yPos(clampedY).toFixed(1)}`;
        })
        .join(" ");
      svg += `<polyline points="${idealPts}" fill="none" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="5,4" />`;
      // Horizontal baseline at S = 1.0x
      const y1 = yPos(1.0);
      svg += `<line x1="${pad.left}" y1="${y1.toFixed(1)}" x2="${W - pad.right}" y2="${y1.toFixed(1)}" stroke="#cbd5e1" stroke-width="1" stroke-dasharray="2,2" />`;
    }

    // Series polylines + points + value labels
    series.forEach((s) => {
      const coords = s.pts.map((p, idx) => `${xPos(idx).toFixed(1)},${yPos(p.y).toFixed(1)}`).join(" ");
      svg += `<polyline points="${coords}" fill="none" stroke="${s.color}" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round" />`;
      s.pts.forEach((p, idx) => {
        const cx = xPos(idx);
        const cy = yPos(p.y);
        svg += `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4.2" fill="#ffffff" stroke="${s.color}" stroke-width="2.4"><title>${esc(s.label)} | ${p.x}w: ${valFmt(p.y)}</title></circle>`;
        // Label final point and peak point cleanly
        if (idx === s.pts.length - 1 || idx === 0) {
          svg += `<text x="${cx.toFixed(1)}" y="${(cy - 8).toFixed(1)}" text-anchor="middle" font-size="10" font-weight="700" fill="${s.color}">${valFmt(p.y)}</text>`;
        }
      });
    });

    svg += `</svg>`;

    const legend = `
      <div class="chart-legend">
        ${series.map((s) => `<span class="legend-item"><span class="legend-swatch" style="background:${s.color}"></span>${esc(s.label)}</span>`).join("")}
        ${showIdealLinear ? `<span class="legend-item"><span class="legend-swatch" style="background:#94a3b8"></span>Ideal Linear (S = P)</span>` : ""}
      </div>
    `;

    container.innerHTML = svg + legend;
  }

  // ---------- SQLite History (Tab 4) ----------
  async function loadHistory() {
    try {
      const data = await apiJson("/api/history");
      const detBody = $("history-det-tbody");
      if (!data.detection_runs.length) {
        detBody.innerHTML = `<tr><td colspan="7" class="empty-state">No detection runs saved yet.</td></tr>`;
      } else {
        detBody.innerHTML = data.detection_runs
          .map(
            (r) => `
            <tr>
              <td class="mono" style="font-size:11px;">${esc(r.created_at)}</td>
              <td class="mono">${esc(r.dataset_name)}</td>
              <td class="mono">${fmtInt(r.total_records)}</td>
              <td class="mono">${r.workers}w</td>
              <td class="mono"><strong>${Number(r.speedup).toFixed(2)}x</strong></td>
              <td class="mono">${fmtInt(r.flagged_count)}</td>
              <td>${r.exact_match ? '<span class="badge badge-clean">Match</span>' : '<span class="badge badge-high">Diff</span>'}</td>
            </tr>
          `
          )
          .join("");
      }

      const benchBody = $("history-bench-tbody");
      if (!data.benchmark_runs.length) {
        benchBody.innerHTML = `<tr><td colspan="5" class="empty-state">No benchmark runs saved yet.</td></tr>`;
      } else {
        benchBody.innerHTML = data.benchmark_runs
          .map(
            (r) => `
            <tr>
              <td class="mono" style="font-size:11px;">${esc(r.created_at)}</td>
              <td class="mono">${esc(r.sizes_label)}</td>
              <td class="mono">${esc(r.workers_label)}</td>
              <td class="mono"><strong>${Number(r.peak_speedup).toFixed(2)}x</strong></td>
              <td><button class="btn btn-teal btn-sm" type="button" data-load-bench="${r.id}">Load Charts</button></td>
            </tr>
          `
          )
          .join("");
      }
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ---------- Event Binding ----------
  function bindEvents() {
    // Tabs
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Source switch (Synthetic vs Upload CSV)
    $("src-btn-synth").addEventListener("click", () => {
      $("src-btn-synth").classList.add("active");
      $("src-btn-csv").classList.remove("active");
      $("panel-synth").style.display = "block";
      $("panel-csv").style.display = "none";
    });
    $("src-btn-csv").addEventListener("click", () => {
      $("src-btn-csv").classList.add("active");
      $("src-btn-synth").classList.remove("active");
      $("panel-csv").style.display = "block";
      $("panel-synth").style.display = "none";
    });

    // Generate & Preview
    $("btn-generate").addEventListener("click", () => generateSynthetic(false));
    $("btn-toggle-preview").addEventListener("click", () => {
      const wrap = $("dataset-preview-wrap");
      wrap.style.display = wrap.style.display === "none" ? "block" : "none";
    });

    // CSV Dropzone
    const dz = $("csv-dropzone");
    const fi = $("csv-file-input");
    dz.addEventListener("click", () => fi.click());
    fi.addEventListener("change", () => {
      if (fi.files && fi.files[0]) uploadCsvFile(fi.files[0]);
      fi.value = "";
    });
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      if (e.dataTransfer.files && e.dataTransfer.files[0]) {
        uploadCsvFile(e.dataTransfer.files[0]);
      }
    });

    // Run Analysis & Open Inspector
    $("btn-run-analysis").addEventListener("click", runAnalysis);
    $("btn-open-inspector").addEventListener("click", () => switchTab("inspector"));

    // Benchmark Presets & Runner
    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.dataset.preset;
        if (p === "quick") {
          $("bench-sizes").value = "5000, 25000, 60000";
          $("bench-repeats").value = "2";
          $("bench-pool-mode").value = "warm";
        } else if (p === "proposal") {
          $("bench-sizes").value = "10000, 50000, 100000";
          $("bench-repeats").value = "2";
          $("bench-pool-mode").value = "warm";
        } else if (p === "overhead") {
          $("bench-sizes").value = "2000, 15000, 50000";
          $("bench-repeats").value = "1";
          $("bench-pool-mode").value = "cold";
        }
        showToast(`Loaded "${btn.textContent}" preset.`);
      });
    });
    $("btn-run-benchmark").addEventListener("click", runBenchmark);

    // Inspector filters & pagination
    let searchTimer = null;
    $("flt-search").addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.inspectorOffset = 0;
        fetchFlaggedPage();
      }, 220);
    });
    $("flt-priority").addEventListener("change", () => {
      state.inspectorOffset = 0;
      fetchFlaggedPage();
    });
    $("flt-indicator").addEventListener("change", () => {
      state.inspectorOffset = 0;
      fetchFlaggedPage();
    });
    $("btn-prev-page").addEventListener("click", () => {
      state.inspectorOffset = Math.max(0, state.inspectorOffset - state.inspectorLimit);
      fetchFlaggedPage();
    });
    $("btn-next-page").addEventListener("click", () => {
      if (state.inspectorOffset + state.inspectorLimit < state.inspectorTotal) {
        state.inspectorOffset += state.inspectorLimit;
        fetchFlaggedPage();
      }
    });

    // Modal close (button, backdrop, and Escape key)
    const closeOrderModal = () => $("order-modal").classList.remove("open");
    $("modal-close").addEventListener("click", (e) => {
      e.stopPropagation();
      closeOrderModal();
    });
    $("order-modal").addEventListener("click", (e) => {
      if (e.target.id === "order-modal") closeOrderModal();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && $("order-modal").classList.contains("open")) {
        closeOrderModal();
      }
    });

    // History buttons & delegated Load Charts handler
    $("history-bench-tbody").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-load-bench]");
      if (!btn) return;
      try {
        const runId = btn.dataset.loadBench;
        const b = await apiJson(`/api/history/benchmark/${runId}`);
        state.lastBenchmark = b;
        renderBenchmarkResults(b);
        switchTab("benchmark");
        showToast(`Loaded benchmark #${runId} into charts.`);
      } catch (err) {
        showToast(err.message, true);
      }
    });
    $("btn-refresh-history").addEventListener("click", loadHistory);
    $("btn-clear-history").addEventListener("click", async () => {
      await apiJson("/api/history", { method: "DELETE" });
      loadHistory();
      showToast("Cleared SQLite run history.");
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    initSystem();
  });
})();
