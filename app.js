/* ==========================================================================
   A股左侧蓄势雷达 · 核心前端逻辑 (零构建原生 JS)
   - 4 盏正向左侧信号灯 + 1 盏反向避雷灯
   - 顶部筛子（市值 / 亮灯数 / 搜索 / 添加股票）+ 催化日历条一键联动
   - ★ 击球区置顶大卡片（3~4 灯，最多 5 只）
   - 自设低吸/放弃备忘价 + 盘中实时触价高亮 + 自动毕业(>7%/涨停) + 自动失效
   - 腾讯财经 0.5s 实时秒刷行情 + Hub 深浅主题同步
   ========================================================================== */
(function () {
  'use strict';

  const STORAGE_KEYS = {
    THEME: 'ashare_left_radar_theme',
    MEMOS: 'ashare_left_radar_memos_v1',
    CUSTOM_STOCKS: 'ashare_left_radar_custom_stocks_v1',
    CUSTOM_CATALYSTS: 'ashare_left_radar_custom_catalysts_v1',
    REMOVED_CODES: 'ashare_left_radar_removed_v1',
  };

  const $ = (id) => document.getElementById(id);

  const state = {
    baseData: null,
    liveQuotes: new Map(), // code -> { name, price, pre_close, pct, turnover, mv_yi }
    memos: loadJson(STORAGE_KEYS.MEMOS, {}),
    customStocks: loadJson(STORAGE_KEYS.CUSTOM_STOCKS, []),
    customCatalysts: loadJson(STORAGE_KEYS.CUSTOM_CATALYSTS, []),
    removedCodes: new Set(loadJson(STORAGE_KEYS.REMOVED_CODES, [])),

    mvFilter: '30-100',
    litFilter: 2,
    sourceFilter: 'all', // 'all' | 'market' | 'custom'
    activeCatalyst: 'all',
    searchQuery: '',
    showInactive: true,
    onlyAlert: false,
    expandedCode: '',
    jsonpSeq: 0,
    pendingAutoCalc: null, // 暂存前端自动 K 线算灯结果

    autoRefresh: true,
    countdown: 60,
    timerId: null,
    isRefreshing: false,
    toastTimer: null,
  };

  /* ==================== 工具函数 ==================== */
  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function loadJson(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      if (raw) return JSON.parse(raw);
    } catch (e) { /* ignore */ }
    return fallback;
  }

  function saveJson(key, val) {
    try {
      localStorage.setItem(key, JSON.stringify(val));
    } catch (e) { /* ignore */ }
  }

  function normalizeCode(raw) {
    const s = String(raw || '').trim().toUpperCase();
    if (/^(SH|SZ|BJ)\d{6}$/.test(s)) return s;
    const m = s.match(/(\d{6})/);
    if (!m) return '';
    const d = m[1];
    if (d.startsWith('60') || d.startsWith('68')) return `SH${d}`;
    if (d.startsWith('00') || d.startsWith('30')) return `SZ${d}`;
    return `BJ${d}`;
  }

  function fmtPct(v) {
    if (v == null || !Number.isFinite(Number(v))) return '--';
    const n = Number(v);
    return `${n > 0 ? '+' : ''}${n.toFixed(2)}%`;
  }

  function pctCls(v) {
    if (v == null || !Number.isFinite(Number(v))) return 'text-muted';
    const n = Number(v);
    return n > 0 ? 'text-up' : n < 0 ? 'text-down' : 'text-muted';
  }

  function fmtPrice(v) {
    if (v == null || !Number.isFinite(Number(v))) return '--';
    return Number(v).toFixed(2);
  }

  function showToast(msg) {
    const el = $('toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('is-show');
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.remove('is-show'), 2300);
  }

  function getBjTodayDate() {
    const now = new Date();
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(now);
    return new Date(`${parts}T00:00:00+08:00`);
  }

  function tradingDaysUntil(dateStr) {
    if (!dateStr) return null;
    const target = new Date(`${dateStr.slice(0, 10)}T00:00:00+08:00`);
    if (Number.isNaN(target.getTime())) return null;
    const today = getBjTodayDate();
    if (target.getTime() === today.getTime()) return 0;
    const step = target > today ? 1 : -1;
    const cur = new Date(today.getTime());
    let cnt = 0;
    while (cur.getTime() !== target.getTime()) {
      cur.setDate(cur.getDate() + step);
      const wd = cur.getDay();
      if (wd !== 0 && wd !== 6) cnt += step;
      if (Math.abs(cnt) > 120) break;
    }
    return cnt;
  }

  function updateTradingPhaseBadge() {
    const el = $('phaseBadge');
    if (!el) return;
    const now = new Date();
    const fmt = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      hour: '2-digit',
      minute: '2-digit',
      weekday: 'short',
      hour12: false,
    });
    const p = {};
    fmt.formatToParts(now).forEach((x) => { p[x.type] = x.value; });
    const h = p.hour === '24' ? 0 : Number(p.hour);
    const m = Number(p.minute);
    const hm = h * 100 + m;
    const isWeekend = p.weekday === 'Sat' || p.weekday === 'Sun';

    el.classList.remove('is-prime');
    if (isWeekend) {
      el.textContent = '周末复盘池';
    } else if (hm >= 1430 && hm <= 1455) {
      el.textContent = '★ 尾盘低吸黄金窗 (14:30-14:50)';
      el.classList.add('is-prime');
    } else if (hm >= 1530) {
      el.textContent = '盘后复盘更新窗';
    } else if ((hm >= 930 && hm <= 1130) || (hm >= 1300 && hm < 1430)) {
      el.textContent = '盘中盯盘监测';
    } else {
      el.textContent = '盘前观察准备';
    }
  }

  /* ==================== 主题同步 ==================== */
  function applyTheme(theme, persist = true) {
    document.documentElement.setAttribute('data-theme', theme);
    if (persist) {
      try { localStorage.setItem(STORAGE_KEYS.THEME, theme); } catch (e) { /* ignore */ }
    }
  }

  window.addEventListener('message', (e) => {
    if (e.data && e.data.type === 'ASHARE_HUB_THEME' && (e.data.theme === 'dark' || e.data.theme === 'light')) {
      applyTheme(e.data.theme, true);
    }
  });

  /* ==================== 腾讯财经极速实时行情 ==================== */
  function fetchGtimgBatch(codes, timeoutMs = 6000) {
    return new Promise((resolve) => {
      if (!codes.length) { resolve(0); return; }
      const syms = codes.map((c) => c.toLowerCase());
      const script = document.createElement('script');
      script.async = true;
      script.charset = 'gbk';
      script.referrerPolicy = 'no-referrer';
      let settled = false;

      const finish = (ok) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (script.parentNode) script.parentNode.removeChild(script);
        let cnt = 0;
        if (ok) {
          syms.forEach((sym, idx) => {
            const raw = window[`v_${sym}`];
            if (typeof raw === 'string' && raw.includes('~')) {
              const parts = raw.split('~');
              if (parts.length >= 46) {
                const toN = (v) => (v !== '' && Number.isFinite(Number(v)) ? Number(v) : null);
                const price = toN(parts[3]);
                if (price != null && price > 0) {
                  state.liveQuotes.set(codes[idx], {
                    name: (parts[1] || '').trim(),
                    price,
                    pre_close: toN(parts[4]),
                    pct: toN(parts[32]),
                    turnover: toN(parts[38]),
                    mv_yi: toN(parts[45]) != null ? Math.round(toN(parts[45]) * 10) / 10 : null,
                  });
                  cnt++;
                }
              }
            }
          });
        }
        resolve(cnt);
      };

      const timer = setTimeout(() => finish(false), timeoutMs);
      script.onload = () => finish(true);
      script.onerror = () => finish(false);
      script.src = `https://qt.gtimg.cn/q=${syms.join(',')}&_=${Date.now()}`;
      document.head.appendChild(script);
    });
  }

  async function refreshLiveQuotes(showFeedback = false) {
    if (state.isRefreshing) return;
    const allStocks = getMergedRawStocks();
    const codes = allStocks.map((s) => s.code);
    if (!codes.length) return;

    state.isRefreshing = true;
    const icon = document.querySelector('#liveQuoteBtn .icon-spin-target');
    if (icon) icon.classList.add('is-spinning');

    let updated = 0;
    try {
      for (let i = 0; i < codes.length; i += 45) {
        updated += await fetchGtimgBatch(codes.slice(i, i + 45));
      }
      const statusEl = $('liveQuoteStatus');
      const nowStr = new Date().toLocaleTimeString('zh-CN', { hour12: false });
      if (updated > 0) {
        if (statusEl) statusEl.textContent = `实时行情已更新 (${updated}只 · ${nowStr})`;
        if (showFeedback) showToast(`已刷新 ${updated} 只标的实时行情`);
      } else {
        if (statusEl) statusEl.textContent = '使用快照价（离线或休市）';
        if (showFeedback) showToast('暂未获取到实时行情，继续展示快照价');
      }
    } finally {
      state.isRefreshing = false;
      if (icon) setTimeout(() => icon.classList.remove('is-spinning'), 350);
      renderAll();
    }
  }

  /* ==================== 东财 JSONP K 线与浏览器端实时算灯 ==================== */
  function fetchJsonp(url, cbParam = 'cb', timeoutMs = 8000) {
    return new Promise((resolve, reject) => {
      const cbName = `__lr_em_${Date.now()}_${++state.jsonpSeq}`;
      const sep = url.includes('?') ? '&' : '?';
      const script = document.createElement('script');
      script.async = true;
      script.referrerPolicy = 'no-referrer';
      let done = false;

      const cleanup = () => {
        clearTimeout(timer);
        try { delete window[cbName]; } catch (e) { window[cbName] = undefined; }
        if (script.parentNode) script.parentNode.removeChild(script);
      };

      const timer = setTimeout(() => {
        if (done) return;
        done = true;
        cleanup();
        reject(new Error('timeout'));
      }, timeoutMs);

      window[cbName] = (data) => {
        if (done) return;
        done = true;
        cleanup();
        resolve(data);
      };

      script.onerror = () => {
        if (done) return;
        done = true;
        cleanup();
        reject(new Error('error'));
      };

      script.src = `${url}${sep}${cbParam}=${cbName}&_=${Date.now()}`;
      document.head.appendChild(script);
    });
  }

  function codeToSecid(code) {
    return code.startsWith('SH') ? `1.${code.slice(2)}` : `0.${code.slice(2)}`;
  }

  async function fetchEmKlineJsonp(code, limit = 250) {
    const secid = codeToSecid(code);
    const url = `https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=${encodeURIComponent(secid)}&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61&klt=101&fqt=1&end=20500101&lmt=${limit}`;
    const res = await fetchJsonp(url, 'cb', 7000);
    const raw = (res && res.data && res.data.klines) || [];
    return raw.map((line) => {
      const p = String(line).split(',');
      return {
        date: p[0],
        open: Number(p[1]),
        close: Number(p[2]),
        high: Number(p[3]),
        low: Number(p[4]),
        vol: Number(p[5]),
        pct: Number(p[8]),
        turn: Number(p[10]),
      };
    }).filter((b) => Number.isFinite(b.close) && b.close > 0);
  }

  function computeSignalsFromKline(bars, idxBars) {
    if (!bars || bars.length < 15) return null;
    const last = bars[bars.length - 1];
    const yearHigh = Math.max(...bars.map((b) => b.high));
    const drawdown = yearHigh > 0 ? Math.round(((last.close - yearHigh) / yearHigh) * 1000) / 10 : null;

    // 1) ⚡ 试盘脚印
    let trial = { on: false, detail: '近10日未检测到显著试盘回踩形态' };
    if (bars.length >= 12) {
      const win = bars.slice(-11);
      for (let i = 1; i < win.length - 2; i++) {
        const pc = win[i - 1].close;
        if (pc <= 0) continue;
        const b = win[i];
        const highPct = ((b.high - pc) / pc) * 100;
        const closePct = ((b.close - pc) / pc) * 100;
        if (highPct >= 5.0 || closePct >= 5.0) {
          const after = win.slice(i + 1, Math.min(win.length, i + 6));
          if (after.length >= 2 && after.length <= 5) {
            const avgVol = after.reduce((acc, x) => acc + x.vol, 0) / after.length;
            const minClose = Math.min(...after.map((x) => x.close));
            if (b.vol > 0 && avgVol <= b.vol * 0.85 && minClose >= pc * 0.985) {
              const daysAgo = win.length - 1 - i;
              trial = {
                on: true,
                detail: `${daysAgo}日前盘中冲高 +${highPct.toFixed(1)}%，随后 ${after.length} 日缩量至 ${Math.round((avgVol / b.vol) * 100)}% 回踩未破起涨点`,
              };
              break;
            }
          }
        }
      }
    }

    // 2) 🧊 地量冰点
    let ice = { on: false, detail: '暂未满足深调横盘与连续3日地量条件' };
    if (bars.length >= 20) {
      const last8 = bars.slice(-8);
      const boxHi = Math.max(...last8.map((x) => x.high));
      const boxLo = Math.min(...last8.map((x) => x.low));
      const boxAmp = boxLo > 0 ? ((boxHi - boxLo) / boxLo) * 100 : 99;
      const vol20 = bars.slice(-20).reduce((a, x) => a + x.vol, 0) / 20;
      const last3 = bars.slice(-3);
      const volRatio20 = vol20 > 0 ? (last3.reduce((a, x) => a + x.vol, 0) / 3) / vol20 : 1;
      const turns3 = last3.map((x) => x.turn).filter((t) => Number.isFinite(t) && t > 0);
      const turnIce = turns3.length === 3 && turns3.every((t) => t >= 0.7 && t <= 3.8);
      if (drawdown != null && drawdown <= -18 && boxAmp <= 20 && (turnIce || volRatio20 <= 0.68)) {
        const tDesc = turns3.length === 3
          ? `近3日换手均 ${(turns3.reduce((a, b) => a + b, 0) / 3).toFixed(2)}%`
          : `近3日量能萎缩至20日均量 ${Math.round(volRatio20 * 100)}%`;
        ice = { on: true, detail: `距高点回撤 ${Math.abs(drawdown).toFixed(1)}%，近8日振幅 ${boxAmp.toFixed(1)}%，${tDesc}` };
      } else {
        ice = { on: false, detail: `回撤 ${Math.abs(drawdown || 0).toFixed(1)}% / 8日振幅 ${boxAmp.toFixed(1)}% / 近3日量能比 ${Math.round(volRatio20 * 100)}%` };
      }
    }

    // 3) 🧲 锁仓抗跌（大盘下跌日对照）
    let lock = { on: false, detail: '近10日未触发大盘下跌逆势抗跌条件' };
    if (idxBars && idxBars.length >= 12 && bars.length >= 12) {
      const idxMap = new Map();
      for (let j = 1; j < idxBars.length; j++) {
        idxMap.set(idxBars[j].date, idxBars[j].pct);
      }
      let downDays = 0;
      let resistDays = 0;
      for (let j = bars.length - 10; j < bars.length; j++) {
        if (j <= 5) continue;
        const ip = idxMap.get(bars[j].date);
        if (ip != null && ip <= -0.35) {
          downDays++;
          const prev5Low = Math.min(...bars.slice(j - 5, j).map((x) => x.low));
          if (bars[j].pct > 0 || bars[j].low >= prev5Low) resistDays++;
        }
      }
      if (downDays >= 1 && resistDays >= Math.max(1, Math.ceil(downDays * 0.6))) {
        lock = { on: true, detail: `近10日大盘下跌 ${downDays} 次，逆势红盘/拒创新低 ${resistDays} 次` };
      }
    }

    const miniBars = bars.slice(-15).map((b) => ({
      date: b.date.slice(-5),
      close: Number(b.close.toFixed(2)),
      pct: Number((b.pct || 0).toFixed(2)),
      vol: Math.round(b.vol),
      turn: Number.isFinite(b.turn) ? Number(b.turn.toFixed(2)) : null,
    }));

    return { yearHigh, drawdown, trial, ice, lock, miniBars };
  }

  /* ==================== 数据融合与规则判定 ==================== */
  function getAllCatalysts() {
    const base = (state.baseData && state.baseData.catalysts) || [];
    const merged = [...base, ...state.customCatalysts].map((ev) => ({
      ...ev,
      t_days: tradingDaysUntil(ev.date),
    }));
    merged.sort((a, b) => {
      const ta = a.t_days == null ? 999 : a.t_days;
      const tb = b.t_days == null ? 999 : b.t_days;
      const aExp = ta < -2 ? 1 : 0;
      const bExp = tb < -2 ? 1 : 0;
      if (aExp !== bExp) return aExp - bExp;
      return ta - tb;
    });
    return merged;
  }

  function getMergedRawStocks() {
    const base = (state.baseData && state.baseData.stocks) || [];
    const map = new Map();
    base.forEach((s) => {
      if (!state.removedCodes.has(s.code)) map.set(s.code, { ...s, isCustom: false });
    });
    state.customStocks.forEach((s) => {
      if (!state.removedCodes.has(s.code)) map.set(s.code, { ...s, isCustom: true, source_tag: s.source_tag || '⭐ 手动自选' });
    });
    return Array.from(map.values());
  }

  function isLimitUp(code, pct) {
    if (pct == null) return false;
    const is20 = code.startsWith('SZ30') || code.startsWith('SH68');
    const is30 = code.startsWith('BJ');
    const th = is30 ? 29.5 : is20 ? 19.6 : 9.8;
    return pct >= th;
  }

  function evaluateAllStocks() {
    const catalysts = getAllCatalysts();
    const catById = new Map(catalysts.map((c) => [c.id, c]));
    const rawList = getMergedRawStocks();

    return rawList.map((raw) => {
      const live = state.liveQuotes.get(raw.code);
      const price = live && live.price != null ? live.price : raw.price;
      const pct = live && live.pct != null ? live.pct : raw.pct;
      const mv_yi = live && live.mv_yi != null ? live.mv_yi : raw.mv_yi;
      const turnover = live && live.turnover != null ? live.turnover : raw.turnover;
      const name = (live && live.name) || raw.name;

      // 实时重算催化倒计时（覆盖静态快照天数）
      const linkedCats = [];
      (raw.catalyst_ids || []).forEach((cid) => {
        if (catById.has(cid)) linkedCats.push(catById.get(cid));
      });
      // 自定义催化若直接绑定了该股 code 或匹配了赛道
      state.customCatalysts.forEach((cc) => {
        const hitCode = Array.isArray(cc.codes) && cc.codes.includes(raw.code);
        const hitSec = (!cc.codes || !cc.codes.length) && cc.sector && cc.sector === raw.sector;
        if ((hitCode || hitSec) && !linkedCats.some((x) => x.id === cc.id)) {
          linkedCats.push(catById.get(cc.id));
        }
      });

      linkedCats.sort((a, b) => {
        const ta = a.t_days == null ? 999 : a.t_days;
        const tb = b.t_days == null ? 999 : b.t_days;
        const ae = ta < -2 ? 1 : 0;
        const be = tb < -2 ? 1 : 0;
        if (ae !== be) return ae - be;
        return Math.abs(ta) - Math.abs(tb);
      });

      const primaryCat = linkedCats[0] || null;
      let sigCat = raw.signals.catalyst;
      let catExpired = false;
      if (primaryCat && primaryCat.t_days != null) {
        const td = primaryCat.t_days;
        if (td >= 0 && td <= 15) {
          sigCat = {
            on: true,
            t_days: td,
            event_id: primaryCat.id,
            event_title: primaryCat.title,
            detail: `${primaryCat.title}（${primaryCat.date}，${td === 0 ? '今日兑现' : `T-${td}天`}）`,
          };
        } else if (td < -2) {
          catExpired = true;
          sigCat = {
            on: false,
            t_days: td,
            event_id: primaryCat.id,
            event_title: primaryCat.title,
            detail: `${primaryCat.title} 已过期 ${Math.abs(td)} 个交易日仍无反应`,
          };
        } else {
          sigCat = {
            on: false,
            t_days: td,
            event_id: primaryCat.id,
            event_title: primaryCat.title,
            detail: `${primaryCat.title}（T-${td}天）`,
          };
        }
      }

      const signals = {
        ...raw.signals,
        catalyst: sigCat,
      };
      const litCount = [signals.trial, signals.ice, signals.lock, signals.catalyst].filter((s) => s && s.on).length;
      const hasRisk = Boolean(signals.risk && signals.risk.on);

      // 备忘价与触价状态
      const memo = state.memos[raw.code] || {};
      const buyPrice = memo.buy != null && memo.buy !== '' && Number.isFinite(Number(memo.buy)) ? Number(memo.buy) : null;
      const stopPrice = memo.stop != null && memo.stop !== '' && Number.isFinite(Number(memo.stop)) ? Number(memo.stop) : null;

      const hitStop = stopPrice != null && price != null && price <= stopPrice;
      const hitBuy = !hitStop && buyPrice != null && price != null && price <= buyPrice;

      // 自动毕业（当日大涨 > +7% 或涨停）
      const isGraduated = pct != null && (pct > 7.0 || isLimitUp(raw.code, pct));
      // 自动失效（催化归零超 2 交易日无反应 或 有效跌破放弃价）
      const isExpired = !isGraduated && (hitStop || catExpired);
      const expiredReason = hitStop
        ? `跌破放弃价 ${fmtPrice(stopPrice)}`
        : catExpired
        ? '催化归零超2日无反应'
        : '';

      // 动态更新距高点回撤
      let drawdown = raw.drawdown_pct;
      if (raw.year_high && price && raw.year_high > 0) {
        drawdown = Math.round(((price - raw.year_high) / raw.year_high) * 1000) / 10;
      }

      return {
        ...raw,
        name,
        price,
        pct,
        mv_yi,
        turnover,
        drawdown_pct: drawdown,
        linkedCatIds: linkedCats.map((c) => c.id),
        signals,
        lit_count: litCount,
        hasRisk,
        memo: { buy: buyPrice, stop: stopPrice },
        hitBuy,
        hitStop,
        isGraduated,
        isExpired,
        expiredReason,
      };
    });
  }

  function matchMvFilter(mv, filter) {
    if (filter === 'all' || mv == null) return true;
    if (filter === '30-100') return mv >= 30 && mv <= 100;
    if (filter === '20-60') return mv >= 20 && mv <= 60;
    if (filter === '50-150') return mv >= 50 && mv <= 150;
    return true;
  }

  function sortStocks(list) {
    return [...list].sort((a, b) => {
      // 1) 红雷强制踢到最底部
      if (a.hasRisk !== b.hasRisk) return a.hasRisk ? 1 : -1;
      // 2) 已失效/已毕业下沉（在红雷之上、活跃标的之下）
      const aInactive = a.isExpired || a.isGraduated ? 1 : 0;
      const bInactive = b.isExpired || b.isGraduated ? 1 : 0;
      if (aInactive !== bInactive) return aInactive - bInactive;
      // 3) 触及低吸价微优先
      if (a.hitBuy !== b.hitBuy) return a.hitBuy ? -1 : 1;
      // 4) 亮灯数量降序
      if (b.lit_count !== a.lit_count) return b.lit_count - a.lit_count;
      // 5) 催化紧迫度（T-N 越小越靠前）
      const ta = a.signals.catalyst && a.signals.catalyst.t_days != null && a.signals.catalyst.t_days >= 0 ? a.signals.catalyst.t_days : 999;
      const tb = b.signals.catalyst && b.signals.catalyst.t_days != null && b.signals.catalyst.t_days >= 0 ? b.signals.catalyst.t_days : 999;
      if (ta !== tb) return ta - tb;
      // 6) 距高点回撤更深者靠前
      return (a.drawdown_pct || 0) - (b.drawdown_pct || 0);
    });
  }

  /* ==================== 渲染：催化日历条 ==================== */
  function renderCatalystStrip(allEvaluated) {
    const strip = $('catalystStrip');
    if (!strip) return;
    const catalysts = getAllCatalysts();

    const countByCat = new Map();
    allEvaluated.forEach((s) => {
      s.linkedCatIds.forEach((cid) => {
        countByCat.set(cid, (countByCat.get(cid) || 0) + 1);
      });
    });

    const parts = [];
    parts.push(`
      <button type="button" class="cat-pill ${state.activeCatalyst === 'all' ? 'is-active' : ''}" data-cat="all">
        <span>全部催化</span>
        <span class="cat-cnt num">${allEvaluated.length}</span>
      </button>
    `);

    catalysts.forEach((ev) => {
      const td = ev.t_days;
      const tLabel = td == null ? '待定' : td === 0 ? '今日兑现' : td > 0 ? `T-${td}天` : `已过${Math.abs(td)}天`;
      const tCls = td != null && td < -2 ? 'is-expired' : td != null && td <= 5 ? 'is-urgent' : '';
      const cnt = countByCat.get(ev.id) || 0;
      const active = state.activeCatalyst === ev.id;
      parts.push(`
        <button type="button" class="cat-pill ${active ? 'is-active' : ''}" data-cat="${esc(ev.id)}" title="${esc(ev.desc || ev.title)}（${esc(ev.date)}）">
          <span>${esc(ev.title)}</span>
          <span class="cat-countdown num ${tCls}">${esc(tLabel)}</span>
          <span class="cat-cnt num">${cnt}只</span>
        </button>
      `);
    });

    strip.innerHTML = parts.join('');
  }

  /* ==================== 渲染：信号灯通用 HTML ==================== */
  function renderFourLightsHtml(s) {
    const { trial, ice, lock, catalyst } = s.signals;
    const tLabel = catalyst && catalyst.on && catalyst.t_days != null
      ? (catalyst.t_days === 0 ? '⏳今日' : `⏳T-${catalyst.t_days}天`)
      : '⏳无近催化';
    return `
      <span class="sig-pill sig-trial ${trial.on ? 'is-on' : 'is-off'}" title="⚡试盘脚印：${esc(trial.detail)}">⚡试盘</span>
      <span class="sig-pill sig-ice ${ice.on ? 'is-on' : 'is-off'}" title="🧊地量冰点：${esc(ice.detail)}">🧊地量</span>
      <span class="sig-pill sig-lock ${lock.on ? 'is-on' : 'is-off'}" title="🧲锁仓/抗跌：${esc(lock.detail)}">🧲锁仓</span>
      <span class="sig-pill sig-cat ${catalyst.on ? 'is-on' : 'is-off'}" title="⏳催化倒计时：${esc(catalyst.detail)}">${esc(tLabel)}</span>
    `;
  }

  function renderMemoButtonHtml(s) {
    const { buy, stop } = s.memo;
    const hasMemo = buy != null || stop != null;
    if (!hasMemo) {
      return `
        <button type="button" class="memo-btn" data-open-memo="${esc(s.code)}" title="点击设置理想低吸价与跌破放弃价">
          <span class="memo-line"><span>+ 设低吸 / 放弃价</span></span>
        </button>
      `;
    }
    const buyDist = buy != null && s.price ? `${(((s.price - buy) / buy) * 100).toFixed(1)}%` : '';
    return `
      <button type="button" class="memo-btn has-memo ${s.hitBuy ? 'is-buy-hit' : ''}" data-open-memo="${esc(s.code)}" title="点击修改备忘价">
        <span class="memo-line">
          <span>低吸 <strong class="num">${buy != null ? fmtPrice(buy) : '--'}</strong></span>
          ${s.hitBuy ? '<span>🎯已触及</span>' : buyDist ? `<span class="text-muted num">${buyDist}</span>` : ''}
        </span>
        <span class="memo-line">
          <span>放弃 <strong class="num">${stop != null ? fmtPrice(stop) : '--'}</strong></span>
          ${s.hitStop ? '<span class="text-up">已跌破</span>' : ''}
        </span>
      </button>
    `;
  }

  /* ==================== 渲染：★ 击球区（最多 5 只） ==================== */
  function renderStrikeZone(scopedList) {
    const box = $('strikeZoneList');
    const sub = $('strikeZoneSub');
    if (!box) return;

    // 3~4 灯且未踩雷、未失效（当日刚起爆 >+7% 的 3~4 灯股也保留灰态提示防追高）
    const eligible = sortStocks(
      scopedList.filter((s) => s.lit_count >= 3 && !s.hasRisk && !s.isExpired)
    ).slice(0, 5);

    const activeReady = eligible.filter((s) => !s.isGraduated).length;
    if (sub) {
      sub.textContent = `当前命中 ${activeReady} 只活跃击球标的（3～4 灯精选 · 最多 5 只，起爆超+7% 自动灰化防追高）`;
    }

    if (!eligible.length) {
      box.innerHTML = `<div class="empty-strike">当前筛选条件下暂无亮起 3～4 盏灯的击球区标的，可放宽市值范围或切换顶部「催化日历」查看全部。</div>`;
      return;
    }

    box.innerHTML = eligible.map((s, idx) => {
      const cardCls = s.isGraduated ? 'is-graduated' : s.hitBuy ? 'is-buy-hit' : '';
      return `
        <div class="strike-card ${cardCls}" data-strike-code="${esc(s.code)}">
          <div class="strike-left">
            <div class="strike-rank num">${idx + 1}</div>
            <div class="strike-name-block">
              <div class="strike-name-line">
                <span class="strike-name" data-toggle-expand="${esc(s.code)}">${esc(s.name)}</span>
                <span class="mv-chip num">${s.mv_yi != null ? `${s.mv_yi}亿` : '--'}</span>
                <span class="sector-chip">${esc(s.sector || '')}</span>
                ${s.source_tag ? `<span class="source-chip ${s.isCustom ? 'is-custom' : ''}">${esc(s.source_tag)}</span>` : ''}
                ${s.isGraduated ? '<span class="state-badge is-graduated">🚀 已起爆·去涨停监控看</span>' : ''}
                ${s.hitBuy ? '<span class="state-badge is-buy">🎯 触及低吸位</span>' : ''}
              </div>
              <div class="strike-sub-line num">
                <span class="text-muted">${esc(s.code.slice(2))}</span>
                <strong>${fmtPrice(s.price)}</strong>
                <span class="${pctCls(s.pct)}">${fmtPct(s.pct)}</span>
                <span class="text-muted">回撤 ${s.drawdown_pct != null ? `${s.drawdown_pct}%` : '--'}</span>
              </div>
            </div>
          </div>

          <div class="strike-lights">
            <span class="lit-badge is-hot num">${s.lit_count}/4灯</span>
            ${renderFourLightsHtml(s)}
          </div>

          <div class="strike-right">
            ${renderMemoButtonHtml(s)}
          </div>
        </div>
      `;
    }).join('');
  }

  /* ==================== 渲染：迷你 15 日 SVG 走势与量能图 ==================== */
  function renderMiniChartSvg(bars) {
    if (!bars || bars.length < 3) {
      return '<div class="text-muted" style="font-size:12px;padding:24px 0;text-align:center;">暂无近期K线缓存</div>';
    }
    const w = 340;
    const h = 112;
    const padX = 10;
    const padTop = 10;
    const priceH = 58;
    const volTop = 76;
    const volH = 26;

    const closes = bars.map((b) => b.close);
    const minP = Math.min(...closes);
    const maxP = Math.max(...closes);
    const spanP = maxP - minP || 1;
    const maxVol = Math.max(...bars.map((b) => b.vol || 1), 1);
    const stepX = (w - padX * 2) / (bars.length - 1);

    const pts = bars.map((b, i) => {
      const x = padX + i * stepX;
      const y = padTop + priceH - ((b.close - minP) / spanP) * priceH;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');

    const volRects = bars.map((b, i) => {
      const x = padX + i * stepX - 4;
      const bh = Math.max(2, ((b.vol || 0) / maxVol) * volH);
      const y = volTop + volH - bh;
      const fill = b.pct >= 4.5 ? '#f59e0b' : b.pct >= 0 ? 'rgba(239,68,68,0.58)' : 'rgba(16,185,129,0.58)';
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="8" height="${bh.toFixed(1)}" rx="1.5" fill="${fill}"><title>${b.date} 收${b.close} (${b.pct > 0 ? '+' : ''}${b.pct}%) 换手${b.turn ?? '--'}%</title></rect>`;
    }).join('');

    return `
      <svg class="spark-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <polyline fill="none" stroke="#38bdf8" stroke-width="2" points="${pts}" />
        ${volRects}
        <text x="${padX}" y="${h - 1}" font-size="9.5" fill="#94a3b8">${esc(bars[0].date)}</text>
        <text x="${w - padX}" y="${h - 1}" font-size="9.5" fill="#94a3b8" text-anchor="end">${esc(bars[bars.length - 1].date)} (橙柱=试盘脉冲)</text>
      </svg>
    `;
  }

  /* ==================== 渲染：蓄势观察列表 ==================== */
  function renderRadarTable(allEvaluated) {
    const tbody = $('radarTableBody');
    const countHint = $('tableCountHint');
    if (!tbody) return;

    const q = state.searchQuery.trim().toLowerCase();
    const filtered = allEvaluated.filter((s) => {
      if (!matchMvFilter(s.mv_yi, state.mvFilter)) return false;
      if (state.activeCatalyst !== 'all' && !s.linkedCatIds.includes(state.activeCatalyst)) return false;
      if (state.sourceFilter === 'market' && s.isCustom) return false;
      if (state.sourceFilter === 'custom' && !s.isCustom) return false;
      if (!s.hasRisk && s.lit_count < state.litFilter) return false;
      if (!state.showInactive && (s.isGraduated || s.isExpired)) return false;
      if (state.onlyAlert && !s.hitBuy) return false;
      if (q) {
        const hay = `${s.name} ${s.code} ${s.sector || ''} ${s.source_tag || ''} ${s.note || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const sorted = sortStocks(filtered);
    if (countHint) {
      const riskCnt = sorted.filter((s) => s.hasRisk).length;
      countHint.textContent = `当前展示 ${sorted.length} 只（按：亮灯数 > 催化紧迫度排序${riskCnt ? ` · ${riskCnt} 只红雷已置底` : ''}）`;
    }

    if (!sorted.length) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:28px;color:var(--text-muted);">当前筛选条件下没有匹配标的，可调整市值、亮灯数或点击「+ 添加股票」。</td></tr>`;
      return;
    }

    const rowsHtml = [];
    sorted.forEach((s) => {
      const rowCls = [
        'stock-row',
        s.hitBuy ? 'is-buy-hit' : '',
        s.hasRisk ? 'is-risk-row' : '',
        s.isGraduated || s.isExpired ? 'is-muted-row' : '',
      ].filter(Boolean).join(' ');

      const ddAbs = s.drawdown_pct != null ? Math.min(60, Math.abs(s.drawdown_pct)) : 0;
      const ddBarPct = Math.round((ddAbs / 50) * 100);

      rowsHtml.push(`
        <tr class="${rowCls}" data-code="${esc(s.code)}">
          <td>
            <div class="name-cell">
              <div class="name-top">
                <span class="stock-title">${esc(s.name)}</span>
                <span class="stock-code num">${esc(s.code.slice(2))}</span>
                <span class="mv-chip num">${s.mv_yi != null ? `${s.mv_yi}亿` : '--'}</span>
                ${s.hitBuy ? '<span class="state-badge is-buy">🎯 触及低吸价</span>' : ''}
                ${s.isGraduated ? '<span class="state-badge is-graduated">🚀 已起爆·去涨停监控看</span>' : ''}
                ${s.isExpired ? `<span class="state-badge is-expired" title="${esc(s.expiredReason)}">⚠️ 逻辑失效·建议移出</span>` : ''}
              </div>
              <div class="name-meta">
                <span>${esc(s.sector || '自选赛道')}</span>
                ${s.source_tag ? `<span class="source-chip ${s.isCustom ? 'is-custom' : ''}">${esc(s.source_tag)}</span>` : ''}
                ${s.turnover != null ? `<span class="num">换手 ${Number(s.turnover).toFixed(2)}%</span>` : ''}
              </div>
            </div>
          </td>
          <td class="num">
            <div class="price-main">${fmtPrice(s.price)}</div>
            <div class="price-pct ${pctCls(s.pct)}">${fmtPct(s.pct)}</div>
          </td>
          <td class="num">
            <div class="dd-val">${s.drawdown_pct != null ? `${s.drawdown_pct}%` : '--'}</div>
            <div class="dd-bar" title="相对近250日高点回撤深度">
              <div class="dd-fill" style="width:${Math.min(100, ddBarPct)}%"></div>
            </div>
          </td>
          <td>
            <div class="lights-cell">
              <span class="lit-badge ${s.lit_count >= 3 && !s.hasRisk ? 'is-hot' : ''} num">${s.lit_count}灯</span>
              ${renderFourLightsHtml(s)}
            </div>
          </td>
          <td>
            ${s.hasRisk
              ? `<span class="risk-pill is-danger" title="${esc(s.signals.risk.detail)}">🔴 ${esc(s.signals.risk.label)}</span>`
              : `<span class="risk-pill is-safe" title="${esc(s.signals.risk.detail)}">🟢 筹码安全</span>`}
          </td>
          <td>${renderMemoButtonHtml(s)}</td>
        </tr>
      `);

      if (state.expandedCode === s.code) {
        const emSec = s.code.toLowerCase();
        const digits = s.code.slice(2);
        const hInfo = s.holder && s.holder.ratio_pct != null
          ? `最新股东户数 ${s.holder.holder_num || '--'} 户（环比 ${s.holder.ratio_pct > 0 ? '+' : ''}${s.holder.ratio_pct}% · ${s.holder.end_date || ''}）`
          : '暂无最新一期股东户数环比数据';
        rowsHtml.push(`
          <tr class="detail-row">
            <td colspan="6">
              <div class="detail-panel">
                <div class="detail-box">
                  <h4>
                    <span>近 15 日走势与量能脉络</span>
                    <span class="num text-muted">年内高 ${fmtPrice(s.year_high)} · PE ${s.pe_ttm ?? '--'}</span>
                  </h4>
                  ${renderMiniChartSvg(s.mini_bars)}
                  <div style="font-size:12px;color:var(--text-secondary);margin-top:6px;">
                    <strong>核心逻辑：</strong>${esc(s.note || '未填写备注')}
                  </div>
                </div>
                <div class="detail-box">
                  <h4>
                    <span>4+1 左侧信号灯定量证据链</span>
                    <span class="text-muted" style="font-weight:500;">${esc(hInfo)}</span>
                  </h4>
                  <div class="evidence-list">
                    <div class="ev-row"><strong>⚡ 试盘脚印：</strong><span>${esc(s.signals.trial.detail)}</span></div>
                    <div class="ev-row"><strong>🧊 地量冰点：</strong><span>${esc(s.signals.ice.detail)}</span></div>
                    <div class="ev-row"><strong>🧲 锁仓抗跌：</strong><span>${esc(s.signals.lock.detail)}</span></div>
                    <div class="ev-row"><strong>⏳ 催化倒计时：</strong><span>${esc(s.signals.catalyst.detail)}</span></div>
                    <div class="ev-row"><strong>🔴 派发避雷：</strong><span class="${s.hasRisk ? 'text-up' : ''}">${esc(s.signals.risk.detail)}</span></div>
                  </div>
                  <div class="detail-actions">
                    <a class="ext-link" href="https://quote.eastmoney.com/${esc(emSec)}.html" target="_blank" rel="noopener noreferrer">东财行情 ↗</a>
                    <a class="ext-link" href="https://stockpage.10jqka.com.cn/${esc(digits)}/" target="_blank" rel="noopener noreferrer">同花顺 F10 ↗</a>
                    <button type="button" class="btn-secondary-sm" data-open-memo="${esc(s.code)}">编辑低吸/放弃价</button>
                    <button type="button" class="btn-danger-ghost" data-remove-code="${esc(s.code)}">移出观察池</button>
                  </div>
                </div>
              </div>
            </td>
          </tr>
        `);
      }
    });

    tbody.innerHTML = rowsHtml.join('');
  }

  /* ==================== 总渲染入口 ==================== */
  function renderAll() {
    updateTradingPhaseBadge();
    const allEvaluated = evaluateAllStocks();
    renderCatalystStrip(allEvaluated);

    // 击球区跟随市值筛选、催化日历与搜索词联动
    const q = state.searchQuery.trim().toLowerCase();
    const scopedForStrike = allEvaluated.filter((s) => {
      if (!matchMvFilter(s.mv_yi, state.mvFilter)) return false;
      if (state.activeCatalyst !== 'all' && !s.linkedCatIds.includes(state.activeCatalyst)) return false;
      if (q && !`${s.name} ${s.code} ${s.sector || ''}`.toLowerCase().includes(q)) return false;
      return true;
    });
    renderStrikeZone(scopedForStrike);
    renderRadarTable(allEvaluated);

    const strikeCnt = scopedForStrike.filter((s) => s.lit_count >= 3 && !s.hasRisk && !s.isExpired && !s.isGraduated).length;
    const hitBuyCnt = allEvaluated.filter((s) => s.hitBuy).length;
    const sumEl = $('summaryStats');
    if (sumEl) {
      sumEl.textContent = `击球区 ${Math.min(5, strikeCnt)} 只 · 观察池 ${allEvaluated.length} 只${hitBuyCnt ? ` · 🎯 ${hitBuyCnt} 只触及低吸` : ''}`;
    }
  }

  /* ==================== 弹窗：添加股票 / 新增催化 / 备忘价 ==================== */
  function openModal(id) {
    const el = $(id);
    if (el) el.hidden = false;
  }

  function closeModal(id) {
    const el = $(id);
    if (el) el.hidden = true;
  }

  function populateCatalystSelect() {
    const sel = $('fStockCatalyst');
    if (!sel) return;
    const cats = getAllCatalysts();
    sel.innerHTML = `<option value="">（不绑定催化事件）</option>` + cats.map((c) => (
      `<option value="${esc(c.id)}">${esc(c.title)}（${esc(c.date)}）</option>`
    )).join('');
  }

  function openMemoModal(code) {
    const list = evaluateAllStocks();
    const s = list.find((x) => x.code === code);
    if (!s) return;
    $('memoStockCode').value = s.code;
    $('memoStockBanner').textContent = `${s.name}（${s.code.slice(2)}） · 现价 ${fmtPrice(s.price)} (${fmtPct(s.pct)})`;
    $('memoBuyInput').value = s.memo.buy != null ? s.memo.buy : '';
    $('memoStopInput').value = s.memo.stop != null ? s.memo.stop : '';
    openModal('memoModal');
    setTimeout(() => $('memoBuyInput').focus(), 40);
  }

  /* ==================== 数据加载与事件绑定 ==================== */
  async function loadBaseData() {
    let payload = null;
    try {
      const resp = await fetch(`./data.json?t=${Date.now()}`, { cache: 'no-store' });
      if (resp.ok) payload = await resp.json();
    } catch (e) { /* fallback */ }
    if (!payload && window.__LEFT_RADAR_FALLBACK__) {
      payload = window.__LEFT_RADAR_FALLBACK__;
    }
    if (!payload) {
      showToast('数据加载失败，请先运行 fetch_left_radar.py');
      return;
    }
    state.baseData = payload;
    const metaEl = $('metaGenerated');
    if (metaEl && payload.meta) {
      const m = payload.meta;
      const scanHint = m.scanned_candidates ? ` · 全市场海选 ${m.scanned_candidates} 只 → 深度扫描 ${m.qualified_smallcaps || m.total_stocks} 只` : '';
      metaEl.textContent = `快照 ${m.generated_at || '--'}${scanHint}`;
    }
    renderAll();
    refreshLiveQuotes(false);
  }

  function startAutoTimer() {
    if (state.timerId) clearInterval(state.timerId);
    state.timerId = setInterval(() => {
      if (!state.autoRefresh) return;
      state.countdown -= 1;
      if (state.countdown <= 0) {
        state.countdown = 60;
        refreshLiveQuotes(false);
      }
      const lbl = $('autoBtnLabel');
      if (lbl) lbl.textContent = `自动监测 · ${state.countdown}s`;
    }, 1000);
  }

  function bindEvents() {
    // 主题切换
    $('themeBtn').addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      applyTheme(next, true);
      showToast(next === 'dark' ? '已切换深色终端模式' : '已切换浅色模式');
    });

    $('liveQuoteBtn').addEventListener('click', () => refreshLiveQuotes(true));

    $('autoBtn').addEventListener('click', () => {
      state.autoRefresh = !state.autoRefresh;
      $('autoBtn').classList.toggle('is-active', state.autoRefresh);
      $('autoBtnLabel').textContent = state.autoRefresh ? `自动监测 · ${state.countdown}s` : '自动监测已暂停';
    });

    // 市值筛子
    $('mvFilterGroup').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-mv]');
      if (!btn) return;
      state.mvFilter = btn.dataset.mv;
      $('mvFilterGroup').querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('is-active', b === btn));
      renderAll();
    });

    // 亮灯筛子
    $('litFilterGroup').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-lit]');
      if (!btn) return;
      state.litFilter = Number(btn.dataset.lit);
      $('litFilterGroup').querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('is-active', b === btn));
      renderAll();
    });

    $('searchInput').addEventListener('input', (e) => {
      state.searchQuery = e.target.value;
      renderAll();
    });

    $('showInactiveChk').addEventListener('change', (e) => {
      state.showInactive = e.target.checked;
      renderAll();
    });

    const srcGroup = $('sourceFilterGroup');
    if (srcGroup) {
      srcGroup.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-src]');
        if (!btn) return;
        state.sourceFilter = btn.dataset.src;
        srcGroup.querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('is-active', b === btn));
        renderAll();
      });
    }

    $('onlyAlertChk').addEventListener('change', (e) => {
      state.onlyAlert = e.target.checked;
      renderAll();
    });

    // 催化日历条点击联动
    $('catalystStrip').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-cat]');
      if (!btn) return;
      const cid = btn.dataset.cat;
      state.activeCatalyst = state.activeCatalyst === cid && cid !== 'all' ? 'all' : cid;
      renderAll();
    });

    // 全局代理：备忘价按钮、展开行、移出观察池
    document.body.addEventListener('click', (e) => {
      const closeBtn = e.target.closest('[data-close-modal]');
      if (closeBtn) {
        closeModal(closeBtn.dataset.closeModal);
        return;
      }

      const memoBtn = e.target.closest('[data-open-memo]');
      if (memoBtn) {
        e.stopPropagation();
        openMemoModal(memoBtn.dataset.openMemo);
        return;
      }

      const rmBtn = e.target.closest('[data-remove-code]');
      if (rmBtn) {
        e.stopPropagation();
        const code = rmBtn.dataset.removeCode;
        state.removedCodes.add(code);
        saveJson(STORAGE_KEYS.REMOVED_CODES, Array.from(state.removedCodes));
        state.expandedCode = '';
        renderAll();
        showToast(`已将 ${code} 移出观察池`);
        return;
      }

      const expandTrigger = e.target.closest('[data-toggle-expand]');
      if (expandTrigger) {
        const code = expandTrigger.dataset.toggleExpand;
        state.expandedCode = state.expandedCode === code ? '' : code;
        renderAll();
        return;
      }

      const tr = e.target.closest('tr.stock-row');
      if (tr && !e.target.closest('button, a, input')) {
        const code = tr.dataset.code;
        state.expandedCode = state.expandedCode === code ? '' : code;
        renderAll();
      }
    });

    // 添加股票弹窗
    $('addStockBtn').addEventListener('click', () => {
      $('stockForm').reset();
      state.pendingAutoCalc = null;
      const hint = $('autoCalcHint');
      if (hint) { hint.hidden = true; hint.textContent = ''; }
      populateCatalystSelect();
      openModal('stockModal');
      setTimeout(() => $('fStockCode').focus(), 40);
    });

    $('lookupStockBtn').addEventListener('click', async () => {
      const code = normalizeCode($('fStockCode').value);
      if (!code) { showToast('请输入有效的 6 位股票代码'); return; }
      $('fStockCode').value = code;
      const btn = $('lookupStockBtn');
      const hint = $('autoCalcHint');
      btn.disabled = true;
      btn.textContent = '回溯K线算灯中…';
      state.pendingAutoCalc = null;

      try {
        const [cnt, barsRes, idxRes] = await Promise.all([
          fetchGtimgBatch([code]),
          fetchEmKlineJsonp(code, 250).catch(() => null),
          fetchEmKlineJsonp('SH000001', 40).catch(() => null),
        ]);
        const q = state.liveQuotes.get(code);
        if (cnt > 0 && q) {
          $('fStockName').value = q.name || '';
          if (q.mv_yi != null) $('fStockMv').value = q.mv_yi;
        }
        const calc = computeSignalsFromKline(barsRes, idxRes);
        if (calc) {
          state.pendingAutoCalc = { code, ...calc };
          if (calc.drawdown != null) $('fStockDd').value = calc.drawdown;
          $('fSigTrial').checked = calc.trial.on;
          $('fSigIce').checked = calc.ice.on;
          $('fSigLock').checked = calc.lock.on;
          if (hint) {
            hint.hidden = false;
            hint.textContent = `已基于近250日真实K线自动算灯：回撤 ${calc.drawdown ?? '--'}% · ⚡试盘(${calc.trial.on ? '亮' : '灭'}) · 🧊地量(${calc.ice.on ? '亮' : '灭'}) · 🧲抗跌(${calc.lock.on ? '亮' : '灭'})`;
          }
          showToast(`已查到 ${q ? q.name : code} 并完成 250 日 K 线自动算灯`);
        } else if (cnt > 0 && q) {
          showToast(`已查到 ${q.name}（现价 ${q.price} · ${q.mv_yi || '--'}亿），K线超时请手动微调信号灯`);
        } else {
          showToast('未自动查到行情，可手动填入名称后保存');
        }
      } finally {
        btn.disabled = false;
        btn.textContent = '查行情+自动算灯';
      }
    });

    $('stockForm').addEventListener('submit', (e) => {
      e.preventDefault();
      const code = normalizeCode($('fStockCode').value);
      const name = $('fStockName').value.trim();
      if (!code || !name) { showToast('请填写正确的代码与股票名称'); return; }

      const live = state.liveQuotes.get(code) || {};
      const autoCalc = state.pendingAutoCalc && state.pendingAutoCalc.code === code ? state.pendingAutoCalc : null;
      const mvVal = $('fStockMv').value ? Number($('fStockMv').value) : (live.mv_yi ?? 60);
      const ddVal = $('fStockDd').value ? Number($('fStockDd').value) : (autoCalc && autoCalc.drawdown != null ? autoCalc.drawdown : -24.0);
      const catId = $('fStockCatalyst').value;
      const sigTrialOn = $('fSigTrial').checked;
      const sigIceOn = $('fSigIce').checked;
      const sigLockOn = $('fSigLock').checked;
      const sigRiskOn = $('fSigRisk').checked;

      const newItem = {
        code,
        name,
        sector: $('fStockSector').value.trim() || '自选观察',
        source_tag: '⭐ 手动自选',
        note: $('fStockNote').value.trim() || '手动加入左侧蓄势雷达',
        price: live.price ?? null,
        pre_close: live.pre_close ?? null,
        pct: live.pct ?? 0,
        mv_yi: mvVal,
        turnover: live.turnover ?? null,
        pe_ttm: null,
        year_high: autoCalc && autoCalc.yearHigh ? autoCalc.yearHigh : (live.price && ddVal < 0 ? Number((live.price / (1 + ddVal / 100)).toFixed(2)) : null),
        drawdown_pct: ddVal,
        holder: null,
        catalyst_ids: catId ? [catId] : [],
        signals: {
          trial: { on: sigTrialOn, detail: autoCalc ? autoCalc.trial.detail : (sigTrialOn ? '手动确认近10日有试盘脉冲并缩量回踩' : '未标记试盘脚印') },
          ice: { on: sigIceOn, detail: autoCalc ? autoCalc.ice.detail : (sigIceOn ? '手动确认深调横盘且连续地量缩量' : '未标记地量冰点') },
          lock: { on: sigLockOn, detail: autoCalc ? autoCalc.lock.detail : (sigLockOn ? '手动确认抗跌/筹码集中锁仓' : '未标记锁仓抗跌') },
          catalyst: { on: false, t_days: null, event_id: catId || null, event_title: '', detail: '暂无近催化' },
          risk: { on: sigRiskOn, label: sigRiskOn ? '手动标记避雷' : '筹码安全', detail: sigRiskOn ? '手动标记存在派发或业绩隐患' : '未见派发隐患' },
        },
        lit_count: 0,
        mini_bars: autoCalc ? autoCalc.miniBars : [],
      };

      state.removedCodes.delete(code);
      saveJson(STORAGE_KEYS.REMOVED_CODES, Array.from(state.removedCodes));

      state.customStocks = state.customStocks.filter((x) => x.code !== code);
      state.customStocks.push(newItem);
      saveJson(STORAGE_KEYS.CUSTOM_STOCKS, state.customStocks);

      const buyV = $('fBuyPrice').value ? Number($('fBuyPrice').value) : null;
      const stopV = $('fStopPrice').value ? Number($('fStopPrice').value) : null;
      if (buyV != null || stopV != null) {
        state.memos[code] = { buy: buyV, stop: stopV };
        saveJson(STORAGE_KEYS.MEMOS, state.memos);
      }

      closeModal('stockModal');
      renderAll();
      refreshLiveQuotes(false);
      showToast(`已将「${name}」加入左侧蓄势雷达`);
    });

    // 新增催化弹窗
    $('addCatalystBtn').addEventListener('click', () => {
      $('catalystForm').reset();
      const d = new Date(Date.now() + 7 * 86400000);
      $('fCatDate').value = d.toISOString().slice(0, 10);
      openModal('catalystModal');
      setTimeout(() => $('fCatTitle').focus(), 40);
    });

    $('catalystForm').addEventListener('submit', (e) => {
      e.preventDefault();
      const title = $('fCatTitle').value.trim();
      const dt = $('fCatDate').value;
      if (!title || !dt) return;
      const rawCodes = $('fCatCodes').value
        .split(/[,，\s]+/)
        .map(normalizeCode)
        .filter(Boolean);
      const newCat = {
        id: `custom_cat_${Date.now()}`,
        title,
        date: dt,
        category: $('fCatCategory').value,
        desc: $('fCatDesc').value.trim() || title,
        codes: rawCodes,
      };
      state.customCatalysts.push(newCat);
      saveJson(STORAGE_KEYS.CUSTOM_CATALYSTS, state.customCatalysts);
      closeModal('catalystModal');
      renderAll();
      showToast(`已新增催化节点「${title}」`);
    });

    // 备忘价表单
    $('memoQuickBtns').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-buy]');
      if (!btn) return;
      const code = $('memoStockCode').value;
      const s = evaluateAllStocks().find((x) => x.code === code);
      if (!s || !s.price) return;
      const bPct = Number(btn.dataset.buy);
      const sPct = Number(btn.dataset.stop);
      $('memoBuyInput').value = (s.price * (1 + bPct / 100)).toFixed(2);
      $('memoStopInput').value = (s.price * (1 + sPct / 100)).toFixed(2);
    });

    $('memoForm').addEventListener('submit', (e) => {
      e.preventDefault();
      const code = $('memoStockCode').value;
      const buy = $('memoBuyInput').value ? Number($('memoBuyInput').value) : null;
      const stop = $('memoStopInput').value ? Number($('memoStopInput').value) : null;
      if (buy == null && stop == null) {
        delete state.memos[code];
      } else {
        state.memos[code] = { buy, stop };
      }
      saveJson(STORAGE_KEYS.MEMOS, state.memos);
      closeModal('memoModal');
      renderAll();
      showToast('备忘价提醒已保存');
    });

    $('clearMemoBtn').addEventListener('click', () => {
      const code = $('memoStockCode').value;
      delete state.memos[code];
      saveJson(STORAGE_KEYS.MEMOS, state.memos);
      closeModal('memoModal');
      renderAll();
      showToast('已清除该股备忘价');
    });

    // 备份导入导出
    $('backupBtn').addEventListener('click', () => openModal('backupModal'));

    $('exportJsonBtn').addEventListener('click', () => {
      const payload = {
        exported_at: new Date().toISOString(),
        memos: state.memos,
        customStocks: state.customStocks,
        customCatalysts: state.customCatalysts,
        removedCodes: Array.from(state.removedCodes),
      };
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `left-radar-backup-${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
      showToast('已导出左侧雷达个人配置');
    });

    $('importJsonInput').addEventListener('change', (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        try {
          const parsed = JSON.parse(String(reader.result || '{}'));
          if (parsed.memos) { state.memos = parsed.memos; saveJson(STORAGE_KEYS.MEMOS, state.memos); }
          if (Array.isArray(parsed.customStocks)) { state.customStocks = parsed.customStocks; saveJson(STORAGE_KEYS.CUSTOM_STOCKS, state.customStocks); }
          if (Array.isArray(parsed.customCatalysts)) { state.customCatalysts = parsed.customCatalysts; saveJson(STORAGE_KEYS.CUSTOM_CATALYSTS, state.customCatalysts); }
          if (Array.isArray(parsed.removedCodes)) { state.removedCodes = new Set(parsed.removedCodes); saveJson(STORAGE_KEYS.REMOVED_CODES, Array.from(state.removedCodes)); }
          closeModal('backupModal');
          renderAll();
          showToast('备份已成功恢复');
        } catch (err) {
          showToast('JSON 格式错误，无法恢复');
        }
      };
      reader.readAsText(file);
    });

    $('resetAllBtn').addEventListener('click', () => {
      state.memos = {};
      state.customStocks = [];
      state.customCatalysts = [];
      state.removedCodes = new Set();
      Object.values(STORAGE_KEYS).forEach((k) => {
        if (k !== STORAGE_KEYS.THEME) localStorage.removeItem(k);
      });
      closeModal('backupModal');
      renderAll();
      showToast('已恢复默认观察池与催化日历');
    });

    // 点击遮罩关闭弹窗
    document.querySelectorAll('.modal-backdrop').forEach((bd) => {
      bd.addEventListener('click', (e) => {
        if (e.target === bd) bd.hidden = true;
      });
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        document.querySelectorAll('.modal-backdrop').forEach((bd) => { bd.hidden = true; });
      }
    });
  }

  /* ==================== 初始化 ==================== */
  bindEvents();
  loadBaseData();
  startAutoTimer();
})();
