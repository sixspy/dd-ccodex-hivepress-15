/** hivepress 前端公共层：登录、请求、导航、提示 */
(function (global) {
  const TOKEN_KEY = "hivepress_token";
  const USER_KEY = "hivepress_user";

  function token() {
    return localStorage.getItem(TOKEN_KEY) || "";
  }

  function user() {
    try {
      return JSON.parse(localStorage.getItem(USER_KEY) || "null");
    } catch (_) {
      return null;
    }
  }

  function saveSession(payload) {
    localStorage.setItem(TOKEN_KEY, payload.token);
    localStorage.setItem(USER_KEY, JSON.stringify(payload.user));
  }

  function clearSession() {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  }

  function toast(msg, isErr) {
    let el = document.getElementById("hp-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "hp-toast";
      el.className = "toast";
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.classList.toggle("err", !!isErr);
    el.classList.add("show");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 3200);
  }

  async function api(path, opts) {
    const options = opts || {};
    const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    const t = token();
    if (t) headers.Authorization = "Bearer " + t;
    const res = await fetch(path, {
      method: options.method || "GET",
      headers,
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    let data = null;
    const text = await res.text();
    try {
      data = text ? JSON.parse(text) : null;
    } catch (_) {
      data = { detail: text };
    }
    if (!res.ok) {
      const detail = (data && data.detail) || res.statusText || "请求失败";
      const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function login(loginName, password) {
    const payload = await api("/api/login", {
      method: "POST",
      body: { login_name: loginName, password },
    });
    saveSession(payload);
    return payload;
  }

  function requireAuth() {
    if (!token()) {
      location.href = "/login.html";
      return false;
    }
    return true;
  }

  function mountNav(active) {
    const links = [
      ["/", "总览", "index"],
      ["/yard.html", "蜂场", "yard"],
      ["/extract.html", "摇蜜", "extract"],
      ["/drums.html", "蜜桶", "drums"],
      ["/grade.html", "定级", "grade"],
      ["/cold.html", "冷库出库", "cold"],
      ["/stubs.html", "空桩与互斥", "stubs"],
    ];
    const nav = document.getElementById("nav");
    if (!nav) return;
    nav.innerHTML = links
      .map(([href, label, key]) => {
        const cls = key === active ? "active" : "";
        return `<a class="${cls}" href="${href}">${label}</a>`;
      })
      .join("");
    const who = document.getElementById("who");
    const u = user();
    if (who && u) {
      who.textContent = `${u.display}（${u.role_code}）`;
    }
    const logout = document.getElementById("logout");
    if (logout) {
      logout.onclick = () => {
        clearSession();
        location.href = "/login.html";
      };
    }
  }

  function badge(text, kind) {
    const k = kind || "";
    return `<span class="badge ${k}">${text}</span>`;
  }

  function fmtBool(v) {
    return v ? "是" : "否";
  }

  /**
   * hivepress-15：定级证行动作映射（定级出证页与任何证列表共用）。
   * 只认后端等级联查下发的 promotable / promote_block_reason：
   * 等外（不合格）影子证 → 红色「等外·禁升正」章，绝不渲染升正按钮（杜绝假绿）；
   * 仅封存且等级合格的影子证 → 绿色升正按钮；正式证 → 正式章。
   */
  function ticketAction(t) {
    if (!t) return "";
    if (!t.is_shadow) {
      return badge("正式", "seal");
    }
    if (t.promotable) {
      return `<button data-promote="${Number(t.id)}" type="button">升正</button>`;
    }
    const reason = t.promote_block_reason || (t.grade === "等外" ? "等外禁止升正" : "待封存");
    const label = t.grade === "等外" ? "等外·禁升正" : "待封存·不可升正";
    return `<span class="badge bad" title="${escapeHtml(reason)}">${label}</span>`;
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fillSelect(sel, rows, valueKey, labelFn) {
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = rows
      .map((r) => `<option value="${r[valueKey]}">${escapeHtml(labelFn(r))}</option>`)
      .join("");
    if (cur) sel.value = cur;
  }

  global.HP = {
    api,
    login,
    logout: clearSession,
    requireAuth,
    mountNav,
    toast,
    user,
    token,
    badge,
    ticketAction,
    fmtBool,
    escapeHtml,
    fillSelect,
  };
})(window);
