const fmtINR = (n) => "₹" + Number(n || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtNum = (n) => Number(n || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

let cachedLedger = null;
let liveQuotes = {};
let intradaySeries = [];
let liveTimer = null;
let isLiveRunning = false;

let intradayChartInstance = null;
let navChartInstance = null;
let utilChartInstance = null;

function getTodayIST() {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
}

function getTimeIST() {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false
  }).format(new Date());
}

function detectRepoDefaults() {
  const ownerInput = document.getElementById("owner");
  const repoInput = document.getElementById("repo");
  const savedOwner = localStorage.getItem("upstox_dash_owner");
  const savedRepo = localStorage.getItem("upstox_dash_repo");

  if (savedOwner) {
    ownerInput.value = savedOwner;
  } else if (window.location.hostname.endsWith(".github.io")) {
    ownerInput.value = window.location.hostname.split(".")[0];
  }

  if (savedRepo) {
    repoInput.value = savedRepo;
  } else if (window.location.hostname.endsWith(".github.io")) {
    const parts = window.location.pathname.split("/").filter(Boolean);
    if (parts.length > 0) repoInput.value = parts[0];
  }
}

function saveRepoPrefs() {
  const owner = document.getElementById("owner").value.trim();
  const repo = document.getElementById("repo").value.trim();
  if (owner) localStorage.setItem("upstox_dash_owner", owner);
  if (repo) localStorage.setItem("upstox_dash_repo", repo);
}

function intradayStorageKey() {
  const repo = document.getElementById("repo").value.trim();
  return `intraday_nav_${repo}_${getTodayIST()}`;
}

function loadSavedIntraday() {
  try {
    const raw = localStorage.getItem(intradayStorageKey());
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) intradaySeries = parsed;
    }
  } catch (_) {}
}

function saveIntraday() {
  try {
    localStorage.setItem(intradayStorageKey(), JSON.stringify(intradaySeries.slice(-600)));
  } catch (_) {}
}

async function loadLedgerJson() {
  saveRepoPrefs();
  const owner = document.getElementById("owner").value.trim();
  const repo = document.getElementById("repo").value.trim();
  const metaSub = document.getElementById("metaSub");
  const url = `https://raw.githubusercontent.com/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/main/upstox_paper_ledger.json?t=${Date.now()}`;

  metaSub.textContent = `Fetching ${owner}/${repo} (main: upstox_paper_ledger.json)...`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} fetching upstox_paper_ledger.json`);
  }
  return res.json();
}

async function fetchRepoIntradaySnapshot() {
  const owner = document.getElementById("owner").value.trim();
  const repo = document.getElementById("repo").value.trim();
  const url = `https://raw.githubusercontent.com/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/main/upstox_intraday_live.json?t=${Date.now()}`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) return null;
  return res.json();
}

async function fetchUpstoxLiveLTP(token, instrumentKeys) {
  if (!instrumentKeys.length) return {};
  const query = instrumentKeys.map(k => encodeURIComponent(k)).join(",");
  const url = `https://api.upstox.com/v3/market-quote/ltp?instrument_key=${query}`;
  const res = await fetch(url, {
    headers: {
      "Authorization": `Bearer ${token}`,
      "Accept": "application/json"
    }
  });
  if (!res.ok) {
    throw new Error(`Upstox API HTTP ${res.status}`);
  }
  const payload = await res.json();
  const data = payload.data || {};
  const out = {};

  for (const [respKey, quote] of Object.entries(data)) {
    const instToken = quote.instrument_token || respKey;
    const ltp = Number(quote.last_price ?? quote.ltp ?? 0);
    const cp = Number(quote.cp ?? quote.close_price ?? 0);
    if (ltp > 0) {
      out[instToken] = { ltp, cp };
    }
  }
  return out;
}

function computeMetrics(data, navHist, closedTrades, latestNav) {
  const startCap = Number(data.starting_capital || (navHist.length ? navHist[0].NAV : 30000000));
  const totalRetPct = startCap > 0 ? ((latestNav / startCap) - 1) * 100 : 0;

  let peak = startCap;
  let maxDdPct = 0;
  const dailyRets = [];
  for (let i = 0; i < navHist.length; i++) {
    const v = Number(navHist[i].NAV || 0);
    if (v > peak) peak = v;
    if (peak > 0) {
      const dd = ((v - peak) / peak) * 100;
      if (dd < maxDdPct) maxDdPct = dd;
    }
    if (i > 0) {
      const prevV = Number(navHist[i - 1].NAV || 0);
      if (prevV > 0) dailyRets.push((v / prevV) - 1);
    }
  }
  if (peak > 0 && latestNav < peak) {
    const liveDd = ((latestNav - peak) / peak) * 100;
    if (liveDd < maxDdPct) maxDdPct = liveDd;
  }
  const curDdPct = peak > 0 ? ((latestNav - peak) / peak) * 100 : 0;

  // Annualized Sharpe (assuming 6% risk-free rate)
  let sharpeText = "—";
  if (dailyRets.length >= 15) {
    const rfDaily = 0.06 / 252;
    const excess = dailyRets.map(r => r - rfDaily);
    const mean = excess.reduce((a, b) => a + b, 0) / excess.length;
    const variance = excess.reduce((a, b) => a + Math.pow(b - mean, 2), 0) / excess.length;
    const std = Math.sqrt(variance);
    if (std > 0) {
      sharpeText = ((mean / std) * Math.sqrt(252)).toFixed(2);
    }
  }

  let cagrText = "N/A";
  let spanText = "Insufficient window";
  if (navHist.length >= 2) {
    const startDate = new Date(navHist[0].Date + "T00:00:00Z");
    const endDate = new Date(navHist[navHist.length - 1].Date + "T00:00:00Z");
    const baseNav = Number(navHist[0].NAV || startCap);
    const days = Math.max(1, Math.round((endDate - startDate) / 86400000));
    spanText = `${days}d (${navHist[0].Date} → ${navHist[navHist.length - 1].Date})`;

    if (days >= 7 && baseNav > 0 && latestNav > 0) {
      const cagr = (Math.pow(latestNav / baseNav, 365.25 / days) - 1) * 100;
      cagrText = `${cagr >= 0 ? "+" : ""}${cagr.toFixed(2)}%`;
    } else {
      cagrText = `${totalRetPct >= 0 ? "+" : ""}${totalRetPct.toFixed(2)}% (raw)`;
    }
  }

  const totalClosed = closedTrades.length;
  const wins = closedTrades.filter(t => Number(t.NetPnL || 0) > 0).length;
  const winRateText = totalClosed > 0 ? `${((wins / totalClosed) * 100).toFixed(1)}%` : "—";
  const winCountText = totalClosed > 0 ? `${wins}W / ${totalClosed - wins}L (${totalClosed} trades)` : "No closed trades yet";

  return { startCap, totalRetPct, maxDdPct, curDdPct, sharpeText, cagrText, spanText, winRateText, winCountText };
}

function renderIntradayChart(prevCloseNav) {
  const elCount = document.getElementById("intradayCount");
  const canvas = document.getElementById("intradayChart");
  if (!canvas) return;
  if (elCount) elCount.textContent = `${intradaySeries.length} points (${getTodayIST()})`;

  const labels = intradaySeries.length ? intradaySeries.map(p => p.time) : ["EOD Baseline"];
  const navPoints = intradaySeries.length ? intradaySeries.map(p => p.nav) : [prevCloseNav];
  const refLine = labels.map(() => prevCloseNav);

  if (!intradayChartInstance) {
    const ctx = canvas.getContext("2d");
    intradayChartInstance = new Chart(ctx, {
      type: "line",
      data: {
        labels,
        datasets: [
          {
            label: "Intraday Live NAV (₹)",
            data: navPoints,
            borderColor: "#38bdf8",
            backgroundColor: "rgba(56, 189, 248, 0.15)",
            fill: true,
            tension: 0.2,
            pointRadius: 2,
            borderWidth: 2
          },
          {
            label: "Prev EOD NAV (₹)",
            data: refLine,
            borderColor: "#64748b",
            borderDash: [5, 5],
            pointRadius: 0,
            borderWidth: 1.5
          }
        ]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { labels: { color: "#cbd5e1", font: { size: 11 } } },
          tooltip: {
            callbacks: {
              label: (ctx) => `${ctx.dataset.label}: ${fmtINR(ctx.parsed.y)}`
            }
          }
        },
        scales: {
          x: { ticks: { color: "#94a3b8", maxTicksLimit: 8 }, grid: { color: "rgba(51,65,85,0.4)" } },
          y: {
            ticks: {
              color: "#94a3b8",
              callback: (v) => "₹" + (Number(v) / 1e7).toFixed(3) + " Cr"
            },
            grid: { color: "rgba(51,65,85,0.4)" }
          }
        }
      }
    });
  } else {
    intradayChartInstance.data.labels = labels;
    intradayChartInstance.data.datasets[0].data = navPoints;
    intradayChartInstance.data.datasets[1].data = refLine;
    intradayChartInstance.update("none");
  }
}

function renderCharts(navHist, startCap) {
  const navCanvas = document.getElementById("navChart");
  const utilCanvas = document.getElementById("utilChart");
  if (!navCanvas || !utilCanvas) return;

  const labels = navHist.map(r => r.Date);
  const navData = navHist.map(r => Number(r.NAV || 0));
  const baseLine = navHist.map(() => startCap);
  const utilPctData = navHist.map(r => {
    const nav = Number(r.NAV || 0);
    const inv = Number(r.Invested || 0);
    return nav > 0 ? Number(((inv / nav) * 100).toFixed(2)) : 0;
  });
  const investedCrData = navHist.map(r => Number((Number(r.Invested || 0) / 1e7).toFixed(4)));

  if (navChartInstance) navChartInstance.destroy();
  if (utilChartInstance) utilChartInstance.destroy();

  navChartInstance = new Chart(navCanvas.getContext("2d"), {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: "Portfolio NAV (₹)",
          data: navData,
          borderColor: "#22c55e",
          backgroundColor: "rgba(34, 197, 94, 0.14)",
          fill: true,
          tension: 0.25,
          pointRadius: labels.length > 60 ? 0 : 2.5,
          borderWidth: 2
        },
        {
          label: "Starting Capital (₹)",
          data: baseLine,
          borderColor: "#64748b",
          borderDash: [5, 5],
          pointRadius: 0,
          borderWidth: 1.5
        }
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { labels: { color: "#cbd5e1", font: { size: 11 } } },
        tooltip: {
          callbacks: {
            label: (ctx) => `${ctx.dataset.label}: ${fmtINR(ctx.parsed.y)}`
          }
        }
      },
      scales: {
        x: { ticks: { color: "#94a3b8", maxTicksLimit: 8 }, grid: { color: "rgba(51,65,85,0.4)" } },
        y: {
          ticks: {
            color: "#94a3b8",
            callback: (v) => "₹" + (Number(v) / 1e7).toFixed(2) + " Cr"
          },
          grid: { color: "rgba(51,65,85,0.4)" }
        }
      }
    }
  });

  utilChartInstance = new Chart(utilCanvas.getContext("2d"), {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: "Capital Utilization (%)",
          data: utilPctData,
          borderColor: "#38bdf8",
          backgroundColor: "rgba(56, 189, 248, 0.16)",
          fill: true,
          tension: 0.2,
          pointRadius: labels.length > 60 ? 0 : 2.5,
          borderWidth: 2,
          yAxisID: "y"
        },
        {
          label: "Invested (₹ Cr)",
          data: investedCrData,
          borderColor: "#f59e0b",
          borderDash: [4, 4],
          pointRadius: 0,
          borderWidth: 1.5,
          yAxisID: "y1"
        }
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { labels: { color: "#cbd5e1", font: { size: 11 } } },
        tooltip: {
          callbacks: {
            label: (ctx) => ctx.datasetIndex === 0
              ? `Utilization: ${ctx.parsed.y.toFixed(2)}%`
              : `Invested: ₹${ctx.parsed.y.toFixed(2)} Cr`
          }
        }
      },
      scales: {
        x: { ticks: { color: "#94a3b8", maxTicksLimit: 8 }, grid: { color: "rgba(51,65,85,0.4)" } },
        y: {
          min: 0,
          max: 100,
          ticks: { color: "#38bdf8", callback: (v) => v + "%" },
          grid: { color: "rgba(51,65,85,0.4)" }
        },
        y1: {
          position: "right",
          min: 0,
          ticks: { color: "#f59e0b", callback: (v) => "₹" + v + " Cr" },
          grid: { drawOnChartArea: false }
        }
      }
    }
  });
}

function renderActivityForDate(selectedDate) {
  if (!cachedLedger) return;
  const data = cachedLedger;
  const navHist = Array.isArray(data.nav_history) ? data.nav_history : [];
  const openBook = data.open_book && typeof data.open_book === "object" ? data.open_book : {};
  const closedTrades = Array.isArray(data.closed_trades) ? data.closed_trades : [];
  const orderAudit = Array.isArray(data.order_audit) ? data.order_audit : [];

  const titleEl = document.getElementById("todayTitle");
  if (titleEl) {
    titleEl.textContent = `Session Activity (${selectedDate}) — Buys, Sells & Stops`;
  }

  const todayBox = document.getElementById("todayActivity");
  if (!todayBox) return;

  const openEntries = Object.entries(openBook).filter(([, pos]) => pos.buy_date === selectedDate);
  const daySells = closedTrades.filter(t => t.SellDate === selectedDate);
  const dayAudit = orderAudit.filter(a => a.Date === selectedDate);

  const items = [];
  const seenBuySyms = new Set();

  for (const [sym, pos] of openEntries) {
    seenBuySyms.add(sym);
    const shares = Number(pos.shares || 0);
    const buyPx = Number(pos.buy_px || 0);
    const cost = Number(pos.total_cost || shares * buyPx);
    items.push(`<div class="act-item"><div><span class="badge buy">BOUGHT</span> <strong>${sym}</strong> — ${shares} shares @ ₹${fmtNum(buyPx)} (Cost: ${fmtINR(cost)})</div><div class="muted">${selectedDate}</div></div>`);
  }

  for (const a of dayAudit) {
    if (a.Side === "BUY" && !seenBuySyms.has(a.Symbol)) {
      items.push(`<div class="act-item"><div><span class="badge buy">BOUGHT</span> <strong>${a.Symbol}</strong> — ${a.Shares} shares · Mode: ${a.Audit?.mode || "RECORDED"}</div><div class="muted">${selectedDate}</div></div>`);
    }
  }

  for (const s of daySells) {
    const cls = Number(s.NetPnL) >= 0 ? "pos" : "neg";
    items.push(`<div class="act-item"><div><span class="badge sell">SOLD</span> <strong>${s.Ticker}</strong> — Buy ₹${fmtNum(s.BuyPx)} → Sell ₹${fmtNum(s.SellPx)} (<span class="${cls}">${Number(s.NetPnL) >= 0 ? "+" : ""}${fmtINR(s.NetPnL)} / ${s.ReturnPct}%</span>) · ${s.Reason}</div><div class="muted">${s.SellDate}</div></div>`);
  }

  const idx = navHist.findIndex(r => r.Date === selectedDate);
  const dayRow = idx >= 0 ? navHist[idx] : null;
  const prevRow = idx > 0 ? navHist[idx - 1] : null;
  const dChange = dayRow && prevRow ? Number(dayRow.NAV) - Number(prevRow.NAV) : 0;

  if (!items.length) {
    const posCount = dayRow ? Number(dayRow.Positions || 0) : Object.keys(openBook).length;
    const breadthInfo = dayRow ? ` | Breadth: ${Number(dayRow.BreadthPct || 0).toFixed(2)}%` : "";
    items.push(`<div class="act-item"><div><span class="badge info">NO NEW BUY/SELL</span> No entry or exit trades executed on <strong>${selectedDate}</strong>. ${posCount} open holdings marked to market (daily NAV delta: <span class="${dChange >= 0 ? "pos" : "neg"}">${dChange >= 0 ? "+" : ""}${fmtINR(dChange)}</span>${breadthInfo}).</div><div class="muted">${selectedDate}</div></div>`);
  } else if (dayRow) {
    items.push(`<div class="act-item"><div class="muted">End-of-day snapshot for <strong>${selectedDate}</strong>: NAV ${fmtINR(dayRow.NAV)} | Invested ${fmtINR(dayRow.Invested)} | Cash ${fmtINR(dayRow.Cash)} | Positions: ${dayRow.Positions} | Breadth: ${Number(dayRow.BreadthPct || 0).toFixed(2)}%</div><div class="muted">EOD</div></div>`);
  }

  todayBox.innerHTML = items.join("");
}

function renderLedger(data, recordIntradayTick = false) {
  cachedLedger = data;
  const navHist = Array.isArray(data.nav_history) ? data.nav_history : [];
  const latestNavRow = navHist.length ? navHist[navHist.length - 1] : null;
  const lastDate = data.last_run_date || (latestNavRow ? latestNavRow.Date : "N/A");
  const openBook = data.open_book && typeof data.open_book === "object" ? data.open_book : {};
  const closedTrades = Array.isArray(data.closed_trades) ? data.closed_trades : [];
  const orderAudit = Array.isArray(data.order_audit) ? data.order_audit : [];

  let totalCost = 0;
  let totalMkt = 0;
  const hasLive = Object.keys(liveQuotes).length > 0;

  const holdingsRows = Object.entries(openBook)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([sym, pos]) => {
      const shares = Number(pos.shares || 0);
      const buyPx = Number(pos.buy_px || 0);
      const eodPx = Number(pos.last_px ?? buyPx);
      const q = pos.instrument_key ? liveQuotes[pos.instrument_key] : null;
      const lastPx = q && q.ltp > 0 ? q.ltp : eodPx;
      const refClose = q && q.cp > 0 ? q.cp : eodPx;
      const dayPct = refClose > 0 ? ((lastPx / refClose) - 1) * 100 : 0;

      const hwm = Math.max(Number(pos.high_watermark ?? lastPx), lastPx);
      const stopPct = Number(pos.trail_stop_pct || 0.25);
      const trailStop = hwm * (1 - stopPct);
      const distToStopPct = lastPx > 0 ? ((lastPx - trailStop) / lastPx) * 100 : 0;

      const cost = Number(pos.total_cost || shares * buyPx);
      const mkt = shares * lastPx;
      const pnl = mkt - cost;
      const retPct = cost > 0 ? ((mkt / cost) - 1) * 100 : 0;
      totalCost += cost;
      totalMkt += mkt;
      return { sym, pos, shares, buyPx, lastPx, dayPct, hwm, stopPct, trailStop, distToStopPct, cost, mkt, pnl, retPct };
    });

  const unrealPnl = totalMkt - totalCost;
  const cashVal = Number(data.cash_balance ?? (latestNavRow ? latestNavRow.Cash : 0));
  const eodNavVal = latestNavRow ? Number(latestNavRow.NAV) : (cashVal + totalMkt);
  const navVal = hasLive ? (cashVal + totalMkt) : eodNavVal;
  const invVal = hasLive ? totalMkt : (latestNavRow ? Number(latestNavRow.Invested) : totalMkt);
  const utilPct = navVal > 0 ? (invVal / navVal) * 100 : 0;

  if (recordIntradayTick) {
    const tLabel = getTimeIST();
    const lastPt = intradaySeries[intradaySeries.length - 1];
    if (!lastPt || lastPt.time !== tLabel) {
      intradaySeries.push({ time: tLabel, nav: Number(navVal.toFixed(2)) });
      saveIntraday();
    }
  }

  const metrics = computeMetrics(data, navHist, closedTrades, navVal);

  const metaSub = document.getElementById("metaSub");
  if (metaSub) {
    const chargesStr = data.cumulative_charges != null ? ` | Charges: ${fmtINR(data.cumulative_charges)}` : "";
    const yieldStr = data.cumulative_liquid_yield != null ? ` | Cash Yield: ${fmtINR(data.cumulative_liquid_yield)}` : "";
    metaSub.textContent = `Last EOD: ${lastDate} | Turnover: ${fmtINR(data.cumulative_turnover)}${chargesStr}${yieldStr} | Circuit holds: ${data.circuit_holds || 0}`;
  }

  const setTxt = (id, txt, cls) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = txt;
    if (cls) el.className = cls;
  };

  setTxt("kpiNav", fmtINR(navVal));
  setTxt("kpiTotalRet", `Total Return: ${metrics.totalRetPct >= 0 ? "+" : ""}${metrics.totalRetPct.toFixed(2)}%`, "hint " + (metrics.totalRetPct >= 0 ? "pos" : "neg"));

  const dayDelta = navVal - eodNavVal;
  const dayDeltaPct = eodNavVal > 0 ? (dayDelta / eodNavVal) * 100 : 0;
  setTxt("kpiDayDelta", `${dayDelta >= 0 ? "+" : ""}${fmtINR(dayDelta)}`, "val " + (dayDelta >= 0 ? "pos" : "neg"));
  setTxt("kpiDayDeltaPct", `${dayDeltaPct >= 0 ? "+" : ""}${dayDeltaPct.toFixed(2)}% vs ${lastDate}`);

  setTxt("kpiCagr", metrics.cagrText, "val " + (metrics.totalRetPct >= 0 ? "pos" : "neg"));
  setTxt("kpiSpan", `${metrics.spanText} · Sharpe: ${metrics.sharpeText}`);

  setTxt("kpiMdd", `${metrics.maxDdPct.toFixed(2)}%`);
  setTxt("kpiMddHint", `Current DD: ${metrics.curDdPct.toFixed(2)}%`);

  setTxt("kpiWinRate", metrics.winRateText);
  setTxt("kpiWinCount", metrics.winCountText);

  setTxt("kpiInvested", fmtINR(invVal));
  setTxt("kpiUtil", `Utilization: ${utilPct.toFixed(1)}% of NAV`);

  setTxt("kpiCash", fmtINR(cashVal));
  setTxt("kpiCount", `Open Holdings: ${holdingsRows.length}`);

  setTxt("kpiUnreal", `${unrealPnl >= 0 ? "+" : ""}${fmtINR(unrealPnl)}`, "val " + (unrealPnl >= 0 ? "pos" : "neg"));
  setTxt("kpiDate", hasLive ? `Live IST ${getTimeIST()}` : `Last Date: ${lastDate}`);

  renderIntradayChart(eodNavVal);
  if (navHist.length && !recordIntradayTick) {
    renderCharts(navHist, metrics.startCap);
  }

  if (!recordIntradayTick) {
    const dateSelect = document.getElementById("dateSelect");
    const allDates = Array.from(new Set([
      ...navHist.map(r => r.Date),
      ...Object.values(openBook).map(p => p.buy_date).filter(Boolean),
      ...closedTrades.map(t => t.SellDate).filter(Boolean),
      ...orderAudit.map(a => a.Date).filter(Boolean)
    ])).sort().reverse();

    if (dateSelect) {
      const prevSelected = dateSelect.value;
      dateSelect.innerHTML = allDates
        .map(d => `<option value="${d}">${d}${d === lastDate ? " (Latest)" : ""}</option>`)
        .join("");

      const activeDate = allDates.includes(prevSelected) ? prevSelected : (allDates[0] || lastDate);
      if (activeDate) {
        dateSelect.value = activeDate;
        renderActivityForDate(activeDate);
      }
    } else if (lastDate) {
      renderActivityForDate(lastDate);
    }
  }

  const hBody = document.getElementById("holdingsBody");
  if (hBody) {
    if (!holdingsRows.length) {
      hBody.innerHTML = `<tr><td colspan="14" class="muted">No open positions in open_book.</td></tr>`;
    } else {
      hBody.innerHTML = holdingsRows.map(r => {
        const cls = r.pnl >= 0 ? "pos" : "neg";
        const dCls = r.dayPct >= 0 ? "pos" : "neg";
        const weightPct = navVal > 0 ? (r.mkt / navVal) * 100 : 0;
        const stopBufferCls = r.distToStopPct <= 5 ? "neg" : (r.distToStopPct <= 10 ? "warn-txt" : "muted");
        return `<tr>
          <td><strong>${r.sym}</strong><div class="muted" style="font-size:0.72rem;">${r.pos.sector || ""}</div></td>
          <td>${r.pos.buy_date || "—"}</td>
          <td>${r.shares}</td>
          <td>₹${fmtNum(r.buyPx)}</td>
          <td>₹${fmtNum(r.lastPx)}</td>
          <td class="${dCls}">${r.dayPct >= 0 ? "+" : ""}${r.dayPct.toFixed(2)}%</td>
          <td>₹${fmtNum(r.hwm)}</td>
          <td>₹${fmtNum(r.trailStop)} <span class="muted">(${(r.stopPct * 100).toFixed(0)}%)</span></td>
          <td class="${stopBufferCls}">${r.distToStopPct.toFixed(1)}%</td>
          <td>${weightPct.toFixed(2)}%</td>
          <td>${fmtINR(r.cost)}</td>
          <td>${fmtINR(r.mkt)}</td>
          <td class="${cls}">${r.pnl >= 0 ? "+" : ""}${fmtINR(r.pnl)}</td>
          <td class="${cls}">${r.retPct >= 0 ? "+" : ""}${r.retPct.toFixed(2)}%</td>
        </tr>`;
      }).join("");
    }
  }

  if (!recordIntradayTick) {
    const cBody = document.getElementById("closedBody");
    if (cBody) {
      if (!closedTrades.length) {
        cBody.innerHTML = `<tr><td colspan="9" class="muted">No closed trades yet.</td></tr>`;
      } else {
        cBody.innerHTML = [...closedTrades].reverse().map(t => {
          const pnl = Number(t.NetPnL || 0);
          const cls = pnl >= 0 ? "pos" : "neg";
          return `<tr>
            <td><strong>${t.Ticker}</strong></td>
            <td>${t.BuyDate}</td>
            <td>${t.SellDate}</td>
            <td>${t.DaysHeld ?? "—"}</td>
            <td>₹${fmtNum(t.BuyPx)}</td>
            <td>₹${fmtNum(t.SellPx)}</td>
            <td class="${cls}">${pnl >= 0 ? "+" : ""}${fmtINR(pnl)}</td>
            <td class="${cls}">${Number(t.ReturnPct || 0).toFixed(2)}%</td>
            <td>${t.Reason || "—"}</td>
          </tr>`;
        }).join("");
      }
    }

    const aBody = document.getElementById("auditBody");
    if (aBody) {
      if (!orderAudit.length) {
        aBody.innerHTML = `<tr><td colspan="5" class="muted">No order audit entries recorded yet.</td></tr>`;
      } else {
        aBody.innerHTML = [...orderAudit].reverse().slice(0, 50).map(a => {
          const mode = a.Audit?.mode || (a.Audit?.status ? `HTTP ${a.Audit.status}` : "LOGGED");
          return `<tr>
            <td>${a.Date}</td>
            <td>${a.Side}</td>
            <td><strong>${a.Symbol}</strong></td>
            <td>${a.Shares}</td>
            <td>${mode}</td>
          </tr>`;
        }).join("");
      }
    }
  }
}

async function pollLiveOnce() {
  if (!cachedLedger) return;
  const dot = document.getElementById("liveDot");
  const statusText = document.getElementById("liveStatusText");
  const tokenEl = document.getElementById("tokenInput");
  const token = tokenEl ? tokenEl.value.trim() : "";
  const openBook = cachedLedger.open_book || {};
  const keys = Object.values(openBook).map(p => p.instrument_key).filter(Boolean);

  try {
    if (token) {
      sessionStorage.setItem("upstox_live_token", token);
      liveQuotes = await fetchUpstoxLiveLTP(token, keys);
      if (dot) dot.className = "dot live";
      if (statusText) statusText.textContent = `Live Feed: Connected to Upstox API (${Object.keys(liveQuotes).length}/${keys.length} quotes @ ${getTimeIST()} IST)`;
      renderLedger(cachedLedger, true);
    } else {
      const snap = await fetchRepoIntradaySnapshot();
      if (snap && snap.quotes) {
        liveQuotes = snap.quotes;
        if (Array.isArray(snap.nav_points) && snap.nav_points.length) {
          intradaySeries = snap.nav_points;
        }
        if (dot) dot.className = "dot warn";
        if (statusText) statusText.textContent = `Live Feed: Synced from repo snapshot (${snap.updated_ist || "N/A"})`;
        renderLedger(cachedLedger, !Array.isArray(snap.nav_points));
      } else {
        if (dot) dot.className = "dot warn";
        if (statusText) statusText.textContent = "Live Feed: Paste Upstox Access Token to stream live quotes";
      }
    }
  } catch (err) {
    if (dot) dot.className = "dot warn";
    if (statusText) statusText.textContent = `Live Feed Error: ${err.message}`;
  }
}

function startLiveLoop() {
  if (liveTimer) clearInterval(liveTimer);
  isLiveRunning = true;
  const btn = document.getElementById("toggleLiveBtn");
  if (btn) {
    btn.textContent = "Stop Live Feed";
    btn.className = "danger";
  }
  pollLiveOnce();
  const pollEl = document.getElementById("pollInterval");
  const ms = Number((pollEl && pollEl.value) || 5000);
  liveTimer = setInterval(pollLiveOnce, ms);
}

function stopLiveLoop() {
  if (liveTimer) clearInterval(liveTimer);
  liveTimer = null;
  isLiveRunning = false;
  const btn = document.getElementById("toggleLiveBtn");
  if (btn) {
    btn.textContent = "Start Live Feed";
    btn.className = "";
  }
  const dot = document.getElementById("liveDot");
  const statusText = document.getElementById("liveStatusText");
  if (dot) dot.className = "dot";
  if (statusText) statusText.textContent = "Live Feed: Paused";
}

async function refresh() {
  try {
    const data = await loadLedgerJson();
    renderLedger(data, false);
    await pollLiveOnce();
  } catch (err) {
    const metaSub = document.getElementById("metaSub");
    const todayBox = document.getElementById("todayActivity");
    if (metaSub) metaSub.textContent = `Error: ${err.message}`;
    if (todayBox) todayBox.innerHTML = `<div class="act-item"><div class="neg">Could not load upstox_paper_ledger.json: ${err.message}</div></div>`;
  }
}

window.addEventListener("DOMContentLoaded", () => {
  detectRepoDefaults();
  const dateSelect = document.getElementById("dateSelect");
  if (dateSelect) dateSelect.addEventListener("change", (e) => renderActivityForDate(e.target.value));

  const refreshBtn = document.getElementById("refreshBtn");
  if (refreshBtn) refreshBtn.addEventListener("click", refresh);

  const toggleLiveBtn = document.getElementById("toggleLiveBtn");
  if (toggleLiveBtn) {
    toggleLiveBtn.addEventListener("click", () => {
      if (isLiveRunning) stopLiveLoop();
      else startLiveLoop();
    });
  }

  const pollInterval = document.getElementById("pollInterval");
  if (pollInterval) {
    pollInterval.addEventListener("change", () => {
      if (isLiveRunning) startLiveLoop();
    });
  }

  const clearIntradayBtn = document.getElementById("clearIntradayBtn");
  if (clearIntradayBtn) {
    clearIntradayBtn.addEventListener("click", () => {
      intradaySeries = [];
      saveIntraday();
      if (cachedLedger) renderLedger(cachedLedger, false);
    });
  }

  const clearTokenBtn = document.getElementById("clearTokenBtn");
  if (clearTokenBtn) {
    clearTokenBtn.addEventListener("click", () => {
      stopLiveLoop();
      sessionStorage.removeItem("upstox_live_token");
      const tokenEl = document.getElementById("tokenInput");
      if (tokenEl) tokenEl.value = "";
      liveQuotes = {};
      if (cachedLedger) renderLedger(cachedLedger, false);
    });
  }

  const tokenEl = document.getElementById("tokenInput");
  const savedToken = sessionStorage.getItem("upstox_live_token");
  if (tokenEl && savedToken) tokenEl.value = savedToken;

  loadSavedIntraday();
  refresh();
});
