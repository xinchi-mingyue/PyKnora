(() => {
  "use strict";

  const TOKEN_KEY = "pyknora.token";
  const WID_KEY = "pyknora.wid";
  const KID_KEY = "pyknora.kid";

  const $ = (id) => document.getElementById(id);
  const state = {
    token: sessionStorage.getItem(TOKEN_KEY) || "",
    profile: null,
    workspaces: [],
    wid: new URLSearchParams(location.search).get("wid") || sessionStorage.getItem(WID_KEY) || "",
    kid: sessionStorage.getItem(KID_KEY) || "",
    kbs: [],
    docs: [],
    cid: null,
    runId: null,
    running: false,
    terminal: false,
    cancelling: false,
    uploading: false,
    outputChars: 0,
    currentAssistant: null,
    abort: null,
    cancelTimer: null,
    generationTimer: null,
    budgetSeconds: 90,
    jobByDoc: new Map(),
    pollByDoc: new Map(),
    citationContent: "",
  };

  class ApiError extends Error {
    constructor(status, code, message, requestId) {
      super(message);
      this.name = "ApiError";
      this.status = status;
      this.code = code;
      this.requestId = requestId;
    }
  }

  // ---------------------------------------------------------------- utils

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function shortId(value) {
    if (!value) return "—";
    const text = String(value);
    return text.length > 16 ? `${text.slice(0, 8)}…${text.slice(-4)}` : text;
  }

  function isUuid(value) {
    return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
  }

  function formatDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function sleep(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
  }

  function toast(message, type = "info") {
    const stack = $("toasts");
    if (!stack) return;
    const node = el("div", `toast ${type}`, message);
    stack.appendChild(node);
    while (stack.children.length > 4) stack.firstElementChild.remove();
    window.setTimeout(() => node.remove(), 4200);
  }

  function setConnection(connected) {
    const pill = $("conn-status");
    pill.classList.toggle("is-off", !connected);
    pill.replaceChildren(el("span", "dot"), document.createTextNode(connected ? "已连接" : "未连接"));
  }

  function handleError(err) {
    if (err instanceof ApiError && err.status === 401) return;
    console.error(err);
    const message = err instanceof ApiError
      ? `${err.message}${err.requestId ? `（${err.requestId}）` : ""}`
      : (err && err.message ? err.message : "请求失败");
    toast(message, "error");
  }

  async function copyText(text) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制到剪贴板", "success");
    } catch {
      toast("复制失败，请手动选择文本", "error");
    }
  }

  // ---------------------------------------------------------------- API

  async function toApiError(response) {
    let payload = {};
    try {
      payload = await response.json();
    } catch {
      // 非 JSON 错误体（例如代理返回的 502 HTML）
    }
    return new ApiError(
      response.status,
      payload.code || "error",
      payload.message || `HTTP ${response.status}`,
      payload.request_id,
    );
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
    let body = options.body;
    if (body !== undefined && !(body instanceof FormData)) {
      headers.set("Content-Type", "application/json");
      body = JSON.stringify(body);
    }
    const response = await fetch(path, {
      method: options.method || "GET",
      headers,
      body,
      signal: options.signal,
    });
    if (!response.ok) {
      const error = await toApiError(response);
      if (response.status === 401) handleUnauthorized(error.message);
      throw error;
    }
    if (response.status === 204) return null;
    const contentType = response.headers.get("content-type") || "";
    return contentType.includes("application/json") ? response.json() : response.text();
  }

  function handleUnauthorized(message) {
    state.token = "";
    state.running = false;
    sessionStorage.removeItem(TOKEN_KEY);
    setConnection(false);
    state.profile = null;
    state.workspaces = [];
    showLogin(message || "登录已过期，请重新登录。");
  }

  // ---------------------------------------------------------------- login

  // ---------------------------------------------------------------- login
  //
  // 两种进入方式，拿到的是同一种令牌：
  //   账号：邮箱 + 密码 → POST /auth/login → 令牌 + 工作区列表（下拉选择）
  //   令牌：本机签发的开发令牌 + 手填工作区 ID（开发者入口，账号体系之外）

  const ROLE_LABEL = { admin: "管理员", contributor: "贡献者", reader: "读者" };
  let loginMode = "account";

  function showLogin(message) {
    const overlay = $("login-view");
    overlay.hidden = false;
    $("login-error").hidden = !message;
    $("login-error").textContent = message || "";
    $("token-input").value = state.token || "";
    $("workspace-input").value = state.wid || "";
    setLoginMode(loginMode);
    renderWorkspacePick();
    setConnection(false);
    window.setTimeout(() => {
      if (loginMode === "account") $("email-input").focus();
      else if (state.token) $("workspace-input").focus();
      else $("token-input").focus();
    }, 30);
  }

  function hideLogin() {
    $("login-view").hidden = true;
  }

  function setLoginMode(mode) {
    loginMode = mode;
    document.querySelectorAll(".login-tab").forEach((tab) => {
      tab.classList.toggle("active", tab.dataset.loginMode === mode);
    });
    $("login-account").hidden = mode !== "account";
    $("login-token").hidden = mode !== "token";
    // 账号方式下，"进入"要等工作区列表加载完才有意义
    $("enter-app").hidden = mode === "account" && !state.workspaces.length;
    // 新建工作区的入口：账号登录后才显示（令牌方式是开发者入口，不走这里）
    document.querySelector(".login-new-ws").hidden =
      mode !== "account" || !state.token;
  }

  function currentWorkspace() {
    return state.workspaces.find((ws) => ws.workspace_id === state.wid) || null;
  }

  function currentRole() {
    const ws = currentWorkspace();
    return ws ? ws.role : "";
  }

  function updateIdentity() {
    const name = state.profile
      ? state.profile.display_name || state.profile.email
      : "";
    const userId = state.token ? state.token.split(".")[0] : "";
    const label = name || (userId ? shortId(userId) : "未登录");
    $("user-label").textContent = label;
    $("user-label").title = state.profile ? state.profile.email || userId : userId || "";
    $("user-role").textContent = currentRole() ? ROLE_LABEL[currentRole()] : "";
    $("user-avatar").textContent = (label || "?").slice(0, 1).toUpperCase();
    const ws = currentWorkspace();
    $("workspace-label").textContent = state.wid
      ? (ws && ws.name) || "工作区"
      : "未连接";
    $("workspace-id").textContent = state.wid ? shortId(state.wid) : "";
    const tokenBadge = $("conn-token");
    tokenBadge.textContent = state.token ? "有效" : "未设置";
    tokenBadge.className = state.token ? "badge ready" : "badge neutral";
    // 成员管理只有 admin 能进：按钮对其他角色直接不显示
    $("members-btn").hidden = currentRole() !== "admin";
  }

  function fillWorkspaceSelect(select, { allowEmpty = false } = {}) {
    const previous = select.value;
    select.replaceChildren();
    state.workspaces.forEach((ws) => {
      const option = el("option", "", `${ws.name}（${ROLE_LABEL[ws.role] || ws.role}）`);
      option.value = ws.workspace_id;
      select.appendChild(option);
    });
    const wanted = state.workspaces.some((ws) => ws.workspace_id === previous)
      ? previous
      : state.wid;
    if (state.workspaces.some((ws) => ws.workspace_id === wanted)) select.value = wanted;
    else if (!allowEmpty && state.workspaces.length) select.value = state.workspaces[0].workspace_id;
  }

  function renderWorkspacePick() {
    const select = $("workspace-select");
    fillWorkspaceSelect(select, { allowEmpty: true });
    const has = state.workspaces.length > 0;
    $("workspace-pick").hidden = !has;
    setLoginMode(loginMode);
  }

  function renderWsSwitch() {
    fillWorkspaceSelect($("ws-switch"));
  }

  async function loadWorkspaces() {
    // 令牌有效但一个工作区都不属于：是正常情况（新注册），不是错误
    const list = await api("/workspaces");
    state.workspaces = Array.isArray(list) ? list : [];
    renderWorkspacePick();
    renderWsSwitch();
  }

  function loginError(message, focusId) {
    $("login-error").hidden = false;
    $("login-error").textContent = message;
    if (focusId) $(focusId).focus();
  }

  async function accountLogin(isRegister) {
    const email = $("email-input").value.trim();
    const password = $("password-input").value;
    if (!email || !password) {
      loginError("请输入邮箱和密码。", !email ? "email-input" : "password-input");
      return;
    }
    const button = $(isRegister ? "do-register" : "do-login");
    button.disabled = true;
    $("login-error").hidden = true;
    try {
      const session = await api(isRegister ? "/auth/register" : "/auth/login", {
        method: "POST",
        body: { email, password },
      });
      // 登录接口已经带回工作区列表，不用再请求一次
      state.token = session.token;
      state.profile = session.user;
      state.workspaces = session.user.workspaces || [];
      sessionStorage.setItem(TOKEN_KEY, state.token);
      renderWorkspacePick();
      renderWsSwitch();
      if (!state.workspaces.length) {
        toast("还没有工作区，先创建一个", "info");
        $("new-ws-name").focus();
      } else if (state.workspaces.length === 1) {
        enterApp();
      } else {
        $("workspace-select").focus();
      }
    } catch (err) {
      loginError(err.message || (isRegister ? "注册失败" : "登录失败"));
    } finally {
      button.disabled = false;
    }
  }

  async function createWorkspaceFromLogin() {
    const name = $("new-ws-name").value.trim();
    if (!name) {
      $("new-ws-name").focus();
      return;
    }
    const button = $("new-ws-btn");
    button.disabled = true;
    try {
      const created = await api("/workspaces", { method: "POST", body: { name } });
      state.workspaces = [...state.workspaces.filter((ws) => ws.workspace_id !== created.workspace_id), created];
      state.wid = created.workspace_id;
      $("new-ws-name").value = "";
      renderWorkspacePick();
      renderWsSwitch();
      toast("工作区已创建", "success");
      enterApp();
    } catch (err) {
      loginError(err.message || "创建失败");
    } finally {
      button.disabled = false;
    }
  }

  async function enterApp() {
    const token = loginMode === "account" ? state.token : $("token-input").value.trim();
    const wid = loginMode === "account" ? $("workspace-select").value : $("workspace-input").value.trim();

    if (!token) {
      loginMode === "account" ? loginError("请先登录。", "email-input") : loginError("请先粘贴访问令牌。", "token-input");
      return;
    }
    if (loginMode === "account" && !isUuid(wid)) {
      loginError("请先创建或选择一个工作区。", "new-ws-name");
      return;
    }
    if (!isUuid(wid)) {
      loginError("工作区 ID 必须是 UUID。", "workspace-input");
      return;
    }

    state.token = token;
    state.wid = wid;
    sessionStorage.setItem(TOKEN_KEY, token);
    sessionStorage.setItem(WID_KEY, wid);
    const url = new URL(location.href);
    url.searchParams.set("wid", wid);
    history.replaceState(null, "", url);
    $("login-error").hidden = true;

    hideLogin();
    updateIdentity();
    setConnection(true);
    try {
      await boot();
    } catch (err) {
      setConnection(false);
      showLogin(err instanceof ApiError && err.status === 404
        ? "工作区不存在，或当前身份无权访问。"
        : (err.message || "连接失败，请检查数据库与令牌。"));
    }
  }

  async function switchWorkspace(wid) {
    if (!isUuid(wid) || wid === state.wid) return;
    if (state.running) {
      toast("正在生成回答，请先取消或等终态再切换工作区。", "info");
      renderWsSwitch();
      return;
    }
    state.wid = wid;
    state.kid = "";
    sessionStorage.setItem(WID_KEY, wid);
    sessionStorage.removeItem(KID_KEY);
    const url = new URL(location.href);
    url.searchParams.set("wid", wid);
    history.replaceState(null, "", url);
    updateIdentity();
    resetChat();
    try {
      await loadKbs();
    } catch (err) {
      handleError(err);
    }
  }

  function logout() {
    state.token = "";
    state.profile = null;
    state.workspaces = [];
    state.wid = "";
    state.kid = "";
    state.kbs = [];
    state.docs = [];
    state.cid = null;
    state.runId = null;
    state.running = false;
    state.terminal = true;
    state.abort?.abort();
    sessionStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(WID_KEY);
    sessionStorage.removeItem(KID_KEY);
    resetChat();
    clearDocs();
    renderKbs();
    $("members-dialog").close();
    updateIdentity();
    setConnection(false);
    loginMode = "account";
    showLogin("");
  }

  // ---------------------------------------------------------------- members
  //
  // 成员管理：列成员、按邮箱邀请、改角色、移出。接口都要求 admin，
  // 前端只是把按钮藏起来，真正的拦截在服务端（require_in member:manage）。

  const ROLE_OPTIONS = ["admin", "contributor", "reader"];

  function currentUserId() {
    // 令牌格式 user_id.expire_at.signature
    return state.token ? state.token.split(".")[0] : "";
  }

  async function openMembers() {
    $("members-error").hidden = true;
    $("members-dialog").showModal();
    await loadMembers();
  }

  async function loadMembers() {
    const list = $("member-list");
    list.replaceChildren(el("div", "muted", "加载中…"));
    try {
      const members = await api(`/workspaces/${encodeURIComponent(state.wid)}/members`);
      list.replaceChildren();
      if (!members.length) list.appendChild(el("div", "muted", "暂无成员"));
      const me = currentUserId();
      members.forEach((member) => {
        const self = member.user_id === me;
        const item = el("div", "member-item");
        const who = el("div", "who");
        who.append(
          el("div", "name", member.display_name || member.email || shortId(member.user_id)),
          el("div", "mail", `${member.email || shortId(member.user_id)}${self ? " · 我" : ""}`),
        );
        const role = document.createElement("select");
        role.setAttribute("aria-label", "角色");
        ROLE_OPTIONS.forEach((value) => {
          const option = el("option", "", ROLE_LABEL[value]);
          option.value = value;
          role.appendChild(option);
        });
        role.value = member.role;
        // 不能改自己的角色（服务端也会 409），所以干脆不给改
        role.disabled = self;
        role.addEventListener("change", () => changeMemberRole(member, role.value, role));
        const remove = el("button", "btn btn-ghost", "移出");
        remove.type = "button";
        remove.hidden = self;
        remove.addEventListener("click", () => removeMember(member));
        item.append(who, role, remove);
        list.appendChild(item);
      });
    } catch (err) {
      list.replaceChildren();
      showMembersError(err);
    }
  }

  function showMembersError(err) {
    $("members-error").hidden = false;
    $("members-error").textContent = err.message || "操作失败";
  }

  async function changeMemberRole(member, role, select) {
    $("members-error").hidden = true;
    try {
      await api(`/workspaces/${encodeURIComponent(state.wid)}/members/${encodeURIComponent(member.user_id)}`, {
        method: "PATCH",
        body: { role },
      });
      toast("角色已更新", "success");
    } catch (err) {
      select.value = member.role;
      showMembersError(err);
    }
  }

  async function removeMember(member) {
    const name = member.display_name || member.email || shortId(member.user_id);
    if (!window.confirm(`把 ${name} 移出这个工作区？对方会立即失去访问权限。`)) return;
    $("members-error").hidden = true;
    try {
      await api(`/workspaces/${encodeURIComponent(state.wid)}/members/${encodeURIComponent(member.user_id)}`, {
        method: "DELETE",
      });
      toast("已移出", "success");
      await loadMembers();
    } catch (err) {
      showMembersError(err);
    }
  }

  async function addMember() {
    const email = $("member-email").value.trim();
    const role = $("member-role").value;
    $("members-error").hidden = true;
    try {
      await api(`/workspaces/${encodeURIComponent(state.wid)}/members`, {
        method: "POST",
        body: { email, role },
      });
      $("member-email").value = "";
      toast("已加入", "success");
      await loadMembers();
    } catch (err) {
      showMembersError(err);
    }
  }

  // ---------------------------------------------------------------- boot / KBs

  async function boot() {
    updateIdentity();
    setConnection(true);
    resetChat();
    await loadKbs();
  }

  async function loadKbs(preferredKid) {
    const list = await api(`/workspaces/${encodeURIComponent(state.wid)}/knowledge-bases`);
    state.kbs = Array.isArray(list) ? list : [];
    const wanted = preferredKid || state.kid;
    const exists = state.kbs.some((kb) => kb.id === wanted);
    state.kid = exists ? wanted : (state.kbs[0] ? state.kbs[0].id : "");
    if (state.kid) sessionStorage.setItem(KID_KEY, state.kid);
    else sessionStorage.removeItem(KID_KEY);
    renderKbs();
    updateKbLabels();
    if (state.kid) await loadDocs();
    else clearDocs();
  }

  function renderKbs() {
    const list = $("kb-list");
    list.replaceChildren();
    if (!state.kbs.length) {
      list.appendChild(el("div", "side-empty", "还没有知识库。点击右上角 + 新建一个。"));
    }
    state.kbs.forEach((kb) => {
      const item = el("button", "kb-item");
      item.type = "button";
      item.classList.toggle("active", kb.id === state.kid);
      if (kb.description) item.title = kb.description;

      const icon = el("span", "kb-icon");
      icon.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v18H6.5A2.5 2.5 0 0 1 4 18.5v-13Z"/><path d="M8 7h8M8 11h6"/></svg>';
      item.append(icon, el("span", "kb-name", kb.name));
      item.addEventListener("click", () => selectKb(kb.id));
      list.appendChild(item);
    });
  }

  async function selectKb(kid) {
    if (state.running) {
      toast("正在生成回答，请先取消或等终态再切换知识库。", "info");
      return;
    }
    if (state.kid === kid) return;
    state.kid = kid;
    sessionStorage.setItem(KID_KEY, kid);
    renderKbs();
    updateKbLabels();
    resetChat();
    try {
      await loadDocs();
    } catch (err) {
      handleError(err);
    }
  }

  function updateKbLabels() {
    const kb = state.kbs.find((item) => item.id === state.kid);
    $("crumb-kb").textContent = kb ? kb.name : "未选择知识库";
    $("chat-kb").textContent = kb ? `仅在「${kb.name}」范围内检索` : "先选择一个知识库";
    $("tab-doc-count").textContent = String(state.docs.length);
    $("send-btn").disabled = state.running || !kb;
    $("choose-file").disabled = !kb || state.uploading;
    $("upload-btn").disabled = !kb || state.uploading || !$("file-input").files.length;
    $("new-chat-btn").disabled = !kb;
  }

  async function createKb() {
    const name = $("kb-name").value.trim();
    const description = $("kb-desc").value.trim();
    const error = $("kb-error");
    if (!name) {
      error.hidden = false;
      error.textContent = "知识库名称不能为空。";
      $("kb-name").focus();
      return;
    }
    const button = $("create-kb");
    button.disabled = true;
    error.hidden = true;
    try {
      const kb = await api(`/workspaces/${encodeURIComponent(state.wid)}/knowledge-bases`, {
        method: "POST",
        body: { name, description },
      });
      $("kb-dialog").close();
      toast("知识库已创建", "success");
      await loadKbs(kb.id);
    } catch (err) {
      error.hidden = false;
      error.textContent = err.message || "创建失败";
    } finally {
      button.disabled = false;
    }
  }

  // ---------------------------------------------------------------- documents

  async function loadDocs() {
    if (!state.kid) {
      clearDocs();
      return;
    }
    $("docs-loading").hidden = false;
    $("docs-empty").hidden = true;
    try {
      const list = await api(
        `/workspaces/${encodeURIComponent(state.wid)}/knowledge-bases/${encodeURIComponent(state.kid)}/documents`,
      );
      state.docs = Array.isArray(list) ? list : [];
      renderDocs();
    } finally {
      $("docs-loading").hidden = true;
    }
  }

  function clearDocs() {
    state.docs = [];
    $("doc-rows").replaceChildren();
    $("docs-empty").hidden = false;
    $("docs-loading").hidden = true;
    $("doc-count").textContent = "共 0 条";
    $("tab-doc-count").textContent = "0";
    updateStats();
  }

  function documentStatus(doc) {
    const job = state.jobByDoc.get(doc.document_id);
    if (job) {
      if (job.status === "failed") {
        return {
          key: "failed",
          label: "失败",
          note: job.error_code || job.error_message || "处理失败",
        };
      }
      if (job.status === "queued" || job.status === "running") {
        return {
          key: "processing",
          label: "处理中",
          note: `${job.status} · 尝试 ${job.attempt_count || 0} 次`,
        };
      }
      if (job.status === "ready") {
        return { key: "ready", label: "已就绪", note: "任务已完成" };
      }
    }
    const status = doc.latest_status || "pending";
    if (status === "failed") {
      return {
        key: "failed",
        label: "失败",
        note: doc.latest_failure_reason || "处理失败",
      };
    }
    if (status === "ready") return { key: "ready", label: "已就绪", note: "" };
    return { key: "processing", label: "等待处理", note: "pending" };
  }

  function makeBadge(kind, text) {
    const badge = el("span", `badge ${kind}`);
    if (kind === "processing") badge.appendChild(el("span", "mini-spinner"));
    else if (kind !== "neutral") badge.appendChild(el("span", "dot"));
    badge.appendChild(document.createTextNode(text));
    return badge;
  }

  function renderDocs() {
    const rows = $("doc-rows");
    rows.replaceChildren();

    const query = $("doc-search").value.trim().toLowerCase();
    const filter = $("doc-filter").value;
    const visible = state.docs.filter((doc) => {
      const name = String(doc.logical_name || "").toLowerCase();
      const status = documentStatus(doc).key;
      return (!query || name.includes(query)) && (filter === "all" || status === filter);
    });

    if (!state.docs.length) {
      $("docs-empty").hidden = false;
    } else {
      $("docs-empty").hidden = true;
    }

    visible.forEach((doc) => rows.appendChild(renderDocRow(doc)));

    if (state.docs.length && !visible.length) {
      const tr = document.createElement("tr");
      const td = el("td", "", "没有匹配的文档");
      td.colSpan = 5;
      td.style.textAlign = "center";
      td.style.color = "var(--subtle)";
      td.style.padding = "26px 16px";
      tr.appendChild(td);
      rows.appendChild(tr);
    }

    $("doc-count").textContent = `共 ${state.docs.length} 条`;
    $("tab-doc-count").textContent = String(state.docs.length);
    updateStats();
  }

  function renderDocRow(doc) {
    const status = documentStatus(doc);
    const tr = document.createElement("tr");

    const docCell = document.createElement("td");
    const docWrap = el("div", "doc-cell");
    const icon = el("span", "doc-icon");
    icon.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M7 3h7l4 4v14H7V3Z"/><path d="M14 3v4h4M10 12h5M10 16h5"/></svg>';
    const meta = el("div");
    meta.appendChild(el("div", "doc-name", doc.logical_name || "未命名文档"));
    meta.appendChild(el("div", "doc-meta", `${shortId(doc.document_id)} · ${status.key === "processing" ? "后台处理中" : "当前版本"}`));
    docWrap.append(icon, meta);
    docCell.appendChild(docWrap);

    const versionCell = el("td", "mono", doc.latest_version ? `v${doc.latest_version}` : "—");

    const statusCell = document.createElement("td");
    const stack = el("div", "status-stack");
    stack.appendChild(makeBadge(status.key, status.label));
    if (status.note) {
      stack.appendChild(el("span", `status-note${status.key === "failed" ? " error" : ""}`, status.note));
    }
    statusCell.appendChild(stack);

    const timeCell = el("td", "muted", formatDate(doc.created_at));

    const actionCell = document.createElement("td");
    const actions = el("div", "row-actions");
    const versionsButton = el("button", "link", "版本");
    versionsButton.type = "button";
    versionsButton.addEventListener("click", () => openVersions(doc));
    actions.appendChild(versionsButton);

    if (status.key === "processing") {
      const job = state.jobByDoc.get(doc.document_id);
      if (job) {
        const jobButton = el("button", "link", "任务");
        jobButton.type = "button";
        jobButton.addEventListener("click", () => openJob(job));
        actions.appendChild(jobButton);
      }
    }

    if (status.key === "failed") {
      const retryButton = el("button", "link", "重试");
      retryButton.type = "button";
      retryButton.addEventListener("click", () => retryDoc(doc, retryButton));
      actions.appendChild(retryButton);
    }

    // 删除入口：后端 Day02 就有 DELETE /documents/{did}，前端一直没接，只能调接口。
    // 只给能写的角色看（读者看不到按钮，服务端仍会再拦一次）。
    if (currentRole() === "admin" || currentRole() === "contributor") {
      const deleteButton = el("button", "link danger", "删除");
      deleteButton.type = "button";
      deleteButton.addEventListener("click", () => deleteDoc(doc, deleteButton));
      actions.appendChild(deleteButton);
    }
    actionCell.appendChild(actions);

    tr.append(docCell, versionCell, statusCell, timeCell, actionCell);
    return tr;
  }

  function updateStats() {
    $("stat-docs").textContent = String(state.docs.length);
    let processing = 0;
    let failed = 0;
    state.docs.forEach((doc) => {
      const status = documentStatus(doc).key;
      if (status === "processing") processing += 1;
      if (status === "failed") failed += 1;
    });
    $("stat-processing").textContent = String(processing);
    $("stat-failed").textContent = String(failed);
  }

  async function openVersions(doc) {
    const body = el("div", "table-loading");
    body.append(el("span", "spinner"), document.createTextNode(" 正在加载版本…"));
    openDetail(doc.logical_name || "文档版本", "版本历史", body);
    try {
      const versions = await api(`/documents/${encodeURIComponent(doc.document_id)}/versions`);
      const list = el("div", "version-list");
      if (!Array.isArray(versions) || !versions.length) {
        list.appendChild(el("div", "side-empty", "没有版本记录。"));
      } else {
        versions.forEach((version) => {
          const item = el("div", "version-item");
          const left = el("div");
          left.appendChild(el("div", "", `v${version.version_no}`));
          left.appendChild(el("div", "meta", `sha ${version.sha256_prefix} · ${formatDate(version.created_at)}`));
          const right = el("div");
          const kind = version.status === "ready" ? "ready" : version.status === "failed" ? "failed" : "processing";
          right.appendChild(makeBadge(kind, version.status === "ready" ? "已就绪" : version.status === "failed" ? "失败" : "处理中"));
          if (version.failure_reason) {
            right.appendChild(el("div", "meta", version.failure_reason));
          }
          item.append(left, right);
          list.appendChild(item);
        });
      }
      $("detail-body").replaceChildren(list);
    } catch (err) {
      $("detail-body").replaceChildren(el("div", "side-empty", err.message || "加载失败"));
    }
  }

  function openJob(job) {
    const dl = el("dl", "kv");
    const fields = [
      ["job_id", job.job_id],
      ["状态", job.status],
      ["尝试次数", job.attempt_count],
      ["error_code", job.error_code || "—"],
      ["error_message", job.error_message || "—"],
      ["创建", formatDate(job.created_at)],
      ["更新", formatDate(job.updated_at)],
    ];
    fields.forEach(([key, value]) => {
      dl.appendChild(el("dt", "", key));
      dl.appendChild(el("dd", "", value === null || value === undefined ? "—" : String(value)));
    });
    openDetail("入库任务", shortId(job.job_id), dl);
  }

  function openDetail(title, subtitle, body) {
    $("detail-title").textContent = title;
    $("detail-subtitle").textContent = subtitle || "";
    $("detail-body").replaceChildren(body);
    const dialog = $("detail-dialog");
    if (!dialog.open) dialog.showModal();
  }

  async function retryDoc(doc, button) {
    button.disabled = true;
    try {
      const job = state.jobByDoc.get(doc.document_id);
      if (job && job.job_id) {
        const updated = await api(`/jobs/${encodeURIComponent(job.job_id)}/retry`, { method: "POST" });
        state.jobByDoc.set(doc.document_id, updated);
        toast(updated.status === "queued" || updated.status === "running" ? "已重新投递任务" : `任务状态：${updated.status}`, "success");
        pollJob(doc.document_id, job.job_id);
      } else {
        const result = await api(`/documents/${encodeURIComponent(doc.document_id)}/retry`, { method: "POST" });
        toast(result.status === "ready" ? "重试完成" : `重试结果：${result.status}`, result.status === "ready" ? "success" : "info");
        await loadDocs();
      }
    } catch (err) {
      handleError(err);
    } finally {
      button.disabled = false;
    }
  }

  async function deleteDoc(doc, button) {
    const name = doc.logical_name || "未命名文档";
    // 逻辑删除会同时清掉片段，引用过它的旧回答也会失效，所以必须二次确认
    const ok = window.confirm(
      `删除《${name}》？\n\n删除后该文档不再可检索，引用它的旧回答会显示为“原文档已删除”。`,
    );
    if (!ok) return;

    button.disabled = true;
    try {
      await api(`/documents/${encodeURIComponent(doc.document_id)}`, { method: "DELETE" });
      state.jobByDoc.delete(doc.document_id);
      state.pollByDoc.delete(doc.document_id);
      $("detail-dialog").close();
      toast("已删除", "success");
      await loadDocs();
    } catch (err) {
      handleError(err);
    } finally {
      button.disabled = false;
    }
  }

  // ---------------------------------------------------------------- upload / jobs

  const UPLOAD_SUFFIXES = [".pdf", ".docx", ".txt", ".md", ".html", ".htm"];
  const UPLOAD_MAX_BYTES = 10 * 1024 * 1024;

  async function uploadFile() {
    const file = $("file-input").files[0];
    if (!file || !state.kid || state.uploading) return;
    const suffix = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
    if (!UPLOAD_SUFFIXES.includes(suffix)) {
      toast("只支持 .pdf / .docx / .txt / .md / .html 文件", "error");
      return;
    }
    if (file.size > UPLOAD_MAX_BYTES) {
      toast("文件超过 10MB 上限", "error");
      return;
    }

    state.uploading = true;
    updateKbLabels();
    $("upload-btn").disabled = true;
    try {
      // 按原始字节上传：PDF / DOCX 是二进制，读成文本再发就坏了
      const form = new FormData();
      form.append("file", file, file.name);
      const result = await api(
        `/workspaces/${encodeURIComponent(state.wid)}/knowledge-bases/${encodeURIComponent(state.kid)}/documents/files`,
        { method: "POST", body: form },
      );
      if (result.job_id) {
        state.jobByDoc.set(result.document_id, {
          job_id: result.job_id,
          document_id: result.document_id,
          document_version_id: result.version_id,
          status: result.status === "ready" ? "ready" : "queued",
          attempt_count: 0,
        });
      }
      await loadDocs();
      if (result.job_id) {
        toast("文档已提交，正在后台处理…", "success");
        pollJob(result.document_id, result.job_id);
      } else {
        toast("内容未变化，没有新建版本", "info");
      }
    } catch (err) {
      handleError(err);
    } finally {
      state.uploading = false;
      $("file-input").value = "";
      $("file-name").textContent = "未选择文件";
      updateKbLabels();
    }
  }

  async function pollJob(documentId, jobId) {
    if (state.pollByDoc.has(documentId)) return;
    state.pollByDoc.set(documentId, true);
    const started = Date.now();
    try {
      while (Date.now() - started < 60000) {
        let job;
        try {
          job = await api(`/jobs/${encodeURIComponent(jobId)}`);
        } catch (err) {
          // 文档被删时任务记录也一起删了：这不是错误，直接安静退出
          if (err instanceof ApiError && err.status === 404) return;
          throw err;
        }
        state.jobByDoc.set(documentId, job);
        renderDocs();
        if (job.status === "ready" || job.status === "failed") {
          await loadDocs();
          toast(job.status === "ready" ? "文档处理完成" : `文档处理失败：${job.error_code || "unknown"}`, job.status === "ready" ? "success" : "error");
          return;
        }
        await sleep(1200);
      }
      toast("任务仍在处理中，请稍后点刷新查看", "info");
    } catch (err) {
      handleError(err);
    } finally {
      state.pollByDoc.delete(documentId);
    }
  }

  // ---------------------------------------------------------------- chat

  function renderChatEmpty() {
    const empty = el("div", "chat-empty");
    empty.id = "chat-empty";
    empty.appendChild(el("div", "chat-empty-icon", "?"));
    empty.appendChild(el("strong", "", "从一个问题开始"));
    empty.appendChild(el("p", "", "回答只使用所选知识库中的证据，并给出可点击的引用。"));
    $("messages").replaceChildren(empty);
  }

  function resetChat() {
    state.abort?.abort();
    clearCancelTimer();
    clearGenerationTimer();
    state.cid = null;
    state.runId = null;
    state.running = false;
    state.terminal = true;
    state.cancelling = false;
    state.currentAssistant = null;
    state.outputChars = 0;
    $("citation-panel").hidden = true;
    $("composer-input").value = "";
    renderChatEmpty();
    updateRunningUi();
  }

  async function ensureConversation() {
    if (state.cid) return state.cid;
    const conversation = await api(`/workspaces/${encodeURIComponent(state.wid)}/conversations`, {
      method: "POST",
      body: {
        kb_ids: [state.kid],
        title: `网页问答 ${new Date().toLocaleString("zh-CN")}`,
      },
    });
    state.cid = conversation.id;
    return state.cid;
  }

  function addUserMessage(text) {
    const wrap = el("div", "msg user");
    wrap.appendChild(el("div", "msg-bubble", text));
    wrap.appendChild(el("div", "msg-meta", new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })));
    $("messages").appendChild(wrap);
    scrollMessages();
  }

  function addAssistantMessage() {
    const wrap = el("div", "msg assistant");
    const avatar = el("div", "msg-avatar", "AI");
    const body = el("div", "msg-body");
    const bubble = el("div", "msg-bubble");
    const textNode = document.createTextNode("");
    bubble.appendChild(textNode);

    const status = el("div", "msg-status");
    status.appendChild(makeBadge("processing", "正在生成"));

    const citeRow = el("div", "cite-row");
    citeRow.hidden = true;

    body.append(bubble, citeRow, status);
    wrap.append(avatar, body);
    $("messages").appendChild(wrap);
    scrollMessages();

    return {
      root: wrap,
      body,
      bubble,
      textNode,
      status,
      citeRow,
      citations: [],
      failed: false,
      cancelled: false,
    };
  }

  function appendToken(assistant, text) {
    if (!text) return;
    assistant.textNode.appendData(text);
    state.outputChars += text.length;
    scrollMessages();
  }

  function addCitation(assistant, data) {
    const chunkId = data.chunk_id;
    if (!chunkId) return;
    assistant.citations.push(data);
    const chip = el("button", "cite-chip");
    chip.type = "button";
    chip.appendChild(el("b", "", `E${data.evidence_rank || assistant.citations.length}`));
    chip.appendChild(el("span", "", data.title || data.document_name || "引用"));
    chip.addEventListener("click", () => openCitation(chunkId));
    assistant.citeRow.hidden = false;
    assistant.citeRow.appendChild(chip);
  }

  function clearCancelTimer() {
    if (state.cancelTimer) window.clearTimeout(state.cancelTimer);
    state.cancelTimer = null;
  }

  function clearGenerationTimer() {
    if (state.generationTimer) window.clearTimeout(state.generationTimer);
    state.generationTimer = null;
  }

  function armGenerationTimer(seconds, assistant) {
    clearGenerationTimer();
    const limit = Number.isFinite(Number(seconds)) ? Math.max(5, Number(seconds)) : 90;
    state.generationTimer = window.setTimeout(() => handleGenerationTimeout(assistant), limit * 1000);
  }

  async function handleGenerationTimeout(assistant) {
    if (!state.running || state.terminal) return;
    // 先给服务端最后一次机会：查 run 终态；查不到才由客户端明确超时
    if (state.runId) {
      await syncRunStatus();
      if (state.terminal) return;
    }
    state.terminal = true;
    state.abort?.abort();
    failAssistant(assistant, {
      code: "client_timeout",
      message: "等待服务端终态超时，请重新提问或查询运行状态",
    });
    setRunning(false);
    toast(state.runId ? "客户端等待超时，可用 run_id 查询服务端状态" : "客户端等待超时，未收到 run_started", "error");
  }

  function finishAssistant(assistant, data) {
    clearCancelTimer();
    clearGenerationTimer();
    assistant.status.replaceChildren();
    const abstained = data.status === "abstained";
    assistant.status.appendChild(makeBadge(abstained ? "neutral" : "ready", abstained ? "已拒答" : "已完成"));
    const usage = data.usage || {};
    assistant.status.appendChild(el("span", "", `provider=${usage.provider || "stub"}`));
    if (typeof usage.output_chars === "number") {
      assistant.status.appendChild(el("span", "", `${usage.output_chars} 字`));
    }
    // Day05：把服务端算好的耗时显示出来。没有这两项时（旧结果、异常终态）不占位，
    // 不能显示成 0ms——那会被读成"极快"，而不是"没有数据"。
    if (typeof usage.ttft_ms === "number") {
      assistant.status.appendChild(el("span", "", `TTFT ${usage.ttft_ms}ms`));
    }
    if (typeof usage.total_ms === "number") {
      assistant.status.appendChild(el("span", "", `合计 ${usage.total_ms}ms`));
    }
    assistant.status.appendChild(el("span", "", `${assistant.citations.length} 条引用`));
    $("chat-hint").textContent = abstained ? "证据不足，已拒答" : "已完成，可继续提问";
  }

  function failAssistant(assistant, error) {
    if (!assistant || assistant.failed) return;
    clearCancelTimer();
    clearGenerationTimer();
    assistant.failed = true;
    assistant.status.replaceChildren(makeBadge("failed", "失败"));
    const code = error && error.code ? error.code : "error";
    const message = error && error.message ? error.message : "生成失败";
    const retryable = error && typeof error.retryable === "boolean" ? ` · retryable=${error.retryable}` : "";
    const box = el("div", "msg-error", `${code} · ${message}${retryable}`);
    assistant.body.insertBefore(box, assistant.status);
    const failedRunId = state.runId;
    if (failedRunId) {
      const query = el("button", "link", "查询服务端状态");
      query.type = "button";
      query.addEventListener("click", async () => {
        const status = await syncRunStatus(failedRunId, assistant);
        if (status === "running") toast("服务端仍在运行", "info");
      });
      assistant.status.appendChild(query);
    }
    if (!assistant.textNode.length) assistant.textNode.appendData("（未生成内容）");
    $("chat-hint").textContent = "生成失败，可重新发送";
  }

  function cancelAssistant(assistant) {
    if (!assistant || assistant.cancelled) return;
    clearCancelTimer();
    clearGenerationTimer();
    assistant.cancelled = true;
    assistant.status.replaceChildren(makeBadge("neutral", "已取消"));
    assistant.status.appendChild(el("span", "", "保留已生成内容"));
    if (!assistant.textNode.length) assistant.textNode.appendData("（已取消）");
    $("chat-hint").textContent = "已取消，可继续提问";
  }

  function setRunning(running) {
    state.running = running;
    updateRunningUi();
  }

  function updateRunningUi() {
    const hasKb = Boolean(state.kid);
    $("send-btn").disabled = state.running || !hasKb;
    $("cancel-btn").disabled = !state.running || !state.runId;
    $("composer-input").disabled = false;
    $("choose-file").disabled = !hasKb || state.uploading;
    $("upload-btn").disabled = !hasKb || state.uploading || !$("file-input").files.length;
    if (state.running) {
      $("chat-hint").textContent = "正在生成…";
    } else if (!hasKb) {
      $("chat-hint").textContent = "先选择一个知识库";
    } else {
      $("chat-hint").textContent = "Enter 发送 · Shift+Enter 换行";
    }
  }

  async function sendCurrent() {
    if (state.running) return;
    if (!state.kid) {
      toast("请先选择一个知识库", "error");
      return;
    }
    const text = $("composer-input").value.trim();
    if (!text) return;

    const empty = $("chat-empty");
    if (empty) empty.remove();
    addUserMessage(text);
    $("composer-input").value = "";
    const assistant = addAssistantMessage();
    state.currentAssistant = assistant;
    state.terminal = false;
    state.cancelling = false;
    state.outputChars = 0;
    state.runId = null;
    state.budgetSeconds = 90;
    setRunning(true);
    // run_started 之前的兜底：防止连接建立了却一个事件都不来
    armGenerationTimer(60, assistant);

    try {
      await ensureConversation();
      if (state.terminal || !state.running) return;
      await readStream(text, assistant);
    } catch (err) {
      if (err && err.name === "AbortError" && state.cancelling) {
        if (!state.terminal) {
          state.terminal = true;
          cancelAssistant(assistant);
        }
      } else if (!state.terminal) {
        // 流中断不等于运行失败：先查服务端终态，查不到再落本地失败
        if (state.runId) {
          await syncRunStatus();
        }
        if (!state.terminal) {
          state.terminal = true;
          failAssistant(assistant, err);
          handleError(err);
        }
      }
    } finally {
      if (!state.terminal && state.running) {
        state.terminal = true;
        failAssistant(assistant, new Error("连接中断，未收到终态事件"));
      }
      clearGenerationTimer();
      setRunning(false);
      state.currentAssistant = null;
    }
  }

  async function readStream(text, assistant) {
    const controller = new AbortController();
    state.abort = controller;
    const response = await fetch(`/conversations/${encodeURIComponent(state.cid)}/messages`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
        Authorization: `Bearer ${state.token}`,
      },
      body: JSON.stringify({ content: text, stream: true }),
      signal: controller.signal,
    });

    if (!response.ok) {
      const error = await toApiError(response);
      if (response.status === 401) handleUnauthorized(error.message);
      throw error;
    }
    if (!response.body) throw new Error("当前浏览器不支持流式读取");

    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let boundary = buffer.indexOf("\n\n");
      while (boundary >= 0) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const event = parseSseFrame(frame);
        if (event) handleSseEvent(event, assistant);
        if (state.terminal) {
          try { await reader.cancel(); } catch { /* already closed */ }
          return;
        }
        boundary = buffer.indexOf("\n\n");
      }
    }
    if (!state.terminal) throw new Error("连接中断，未收到终态事件");
  }

  function parseSseFrame(raw) {
    let type = "message";
    const data = [];
    raw.split(/\r?\n/).forEach((line) => {
      if (!line || line.startsWith(":")) return;
      const colon = line.indexOf(":");
      if (colon < 0) return;
      const field = line.slice(0, colon);
      let value = line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "event") type = value;
      else if (field === "data") data.push(value);
    });
    if (!data.length) return null;
    try {
      return { type, data: JSON.parse(data.join("\n")) };
    } catch {
      return null;
    }
  }

  function handleSseEvent(event, assistant) {
    if (state.terminal) return;
    const data = event.data || {};
    if (event.type === "run_started") {
      state.runId = data.run_id || null;
      state.terminal = false;
      const budget = Number(data.budget && data.budget.max_duration_seconds);
      state.budgetSeconds = Number.isFinite(budget) && budget > 0 ? budget : 90;
      // 给服务端 10 秒收尾余量；超时后先查 /agent-runs，再决定是否客户端兜底
      armGenerationTimer(state.budgetSeconds + 10, assistant);
      updateRunningUi();
      return;
    }
    if (event.type === "token") {
      appendToken(assistant, data.text || "");
      return;
    }
    if (event.type === "citation") {
      addCitation(assistant, data);
      return;
    }
    if (event.type === "run_completed") {
      state.terminal = true;
      finishAssistant(assistant, data);
      setRunning(false);
      return;
    }
    if (event.type === "run_failed") {
      state.terminal = true;
      failAssistant(assistant, data.error || {});
      setRunning(false);
      return;
    }
    if (event.type === "run_cancelled") {
      state.terminal = true;
      cancelAssistant(assistant);
      setRunning(false);
    }
  }

  async function cancelCurrent() {
    if (!state.runId || !state.running) return;
    state.cancelling = true;
    $("cancel-btn").disabled = true;
    try {
      await api(`/agent-runs/${encodeURIComponent(state.runId)}/cancel`, { method: "POST" });
      toast("已请求取消，等待服务端终态…", "info");
      state.cancelTimer = window.setTimeout(async () => {
        if (!state.running) return;
        const status = await syncRunStatus();
        // 不以“断开连接”冒充取消：只有服务端终态才改 UI
        if (status === "running") {
          toast("取消请求已发送，服务端仍在收尾…", "info");
          $("cancel-btn").disabled = false;
        } else if (status === null) {
          $("cancel-btn").disabled = false;
        }
      }, 4000);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        toast("运行已经结束", "info");
        await syncRunStatus();
      } else {
        handleError(err);
      }
    }
  }

  async function syncRunStatus(runId = state.runId, assistant = state.currentAssistant) {
    if (!runId) return null;
    let run;
    try {
      run = await api(`/agent-runs/${encodeURIComponent(runId)}`);
    } catch (err) {
      handleError(err);
      return null;
    }
    if (!run || !run.status) return null;
    if (run.status === "running") return "running";
    if (!assistant) return run.status;

    // 旧消息上的“查询状态”只提示，不改当前对话的 UI
    if (runId !== state.runId) {
      toast(`服务端状态：${run.status}`, run.status === "failed" ? "error" : "info");
      return run.status;
    }

    if (run.status === "completed" || run.status === "abstained") {
      state.terminal = true;
      finishAssistant(assistant, { status: run.status, usage: run.usage || {} });
      setRunning(false);
    } else if (run.status === "failed") {
      state.terminal = true;
      failAssistant(assistant, { code: run.error_code || "error", message: "运行失败" });
      setRunning(false);
    } else if (run.status === "cancelled") {
      state.terminal = true;
      cancelAssistant(assistant);
      setRunning(false);
    } else {
      return run.status;
    }
    // 终态已从服务端确认，可以安全关闭流
    state.abort?.abort();
    return run.status;
  }

  function newChat() {
    if (state.running) {
      toast("正在生成回答，请先取消或等终态。", "info");
      return;
    }
    resetChat();
  }

  function scrollMessages() {
    const messages = $("messages");
    messages.scrollTop = messages.scrollHeight;
  }

  // ---------------------------------------------------------------- citation

  async function openCitation(chunkId) {
    const panel = $("citation-panel");
    panel.hidden = false;
    $("cite-title").textContent = "加载中…";
    $("cite-meta").textContent = "—";
    $("cite-chunk").textContent = shortId(chunkId);
    $("cite-quote").textContent = "正在读取引用原文…";
    $("cite-status").textContent = "服务端会重新校验权限与版本";
    state.citationContent = "";
    try {
      const data = await api(`/citations/${encodeURIComponent(chunkId)}`);
      $("cite-title").textContent = data.document_name || "引用原文";
      $("cite-meta").textContent = formatPosition(data.source_position);
      $("cite-chunk").textContent = shortId(data.chunk_id || chunkId);
      $("cite-quote").textContent = data.content || "（无正文）";
      $("cite-status").textContent = "已重新校验权限与版本";
      state.citationContent = data.content || "";
    } catch (err) {
      $("cite-title").textContent = "引用不可用";
      $("cite-meta").textContent = "—";
      $("cite-quote").textContent = err instanceof ApiError && err.status === 404
        ? "引用不存在，或当前身份已无权访问。"
        : (err.message || "加载失败");
      $("cite-status").textContent = "未返回正文";
    }
  }

  function formatPosition(position) {
    if (!position) return "—";
    let value = position;
    if (typeof value === "string") {
      try { value = JSON.parse(value); } catch { return position; }
    }
    if (!value || typeof value !== "object") return String(position);
    const parts = [];
    if (value.section) parts.push(value.section);
    if (value.page !== undefined && value.page !== null) parts.push(`第 ${value.page} 页`);
    if (value.char_start !== undefined && value.char_end !== undefined) {
      parts.push(`字符 ${value.char_start}–${value.char_end}`);
    }
    if (value.para !== undefined) parts.push(`段落 ${value.para}`);
    if (value.block !== undefined) parts.push(`块 ${value.block}`);
    return parts.length ? parts.join(" · ") : "片段";
  }

  // ---------------------------------------------------------------- tabs / detail / bindings

  function switchTab(name) {
    document.querySelectorAll(".tab").forEach((tab) => {
      const active = tab.dataset.tab === name;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    });
    $("panel-docs").classList.toggle("active", name === "docs");
    $("panel-chat").classList.toggle("active", name === "chat");
    $("page-title").textContent = name === "docs" ? "文档管理" : "知识问答";
    $("crumb-view").textContent = name === "docs" ? "文档管理" : "知识问答";
    if (name === "chat") scrollMessages();
  }

  function bind() {
    document.querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => switchTab(tab.dataset.tab));
    });

    $("logout-btn").addEventListener("click", logout);
    $("switch-token-btn").addEventListener("click", logout);
    $("do-login").addEventListener("click", () => accountLogin(false));
    $("do-register").addEventListener("click", () => accountLogin(true));
    $("new-ws-btn").addEventListener("click", createWorkspaceFromLogin);
    ["email-input", "password-input"].forEach((id) => {
      $(id).addEventListener("keydown", (event) => {
        if (event.key === "Enter") accountLogin(false);
      });
    });
    $("new-ws-name").addEventListener("keydown", (event) => {
      if (event.key === "Enter") createWorkspaceFromLogin();
    });
    document.querySelectorAll(".login-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        $("login-error").hidden = true;
        setLoginMode(tab.dataset.loginMode);
      });
    });
    $("workspace-select").addEventListener("change", () => {
      state.wid = $("workspace-select").value;
    });
    $("ws-switch").addEventListener("change", () => switchWorkspace($("ws-switch").value));
    $("members-btn").addEventListener("click", openMembers);
    $("members-close").addEventListener("click", () => $("members-dialog").close());
    $("member-add-btn").addEventListener("click", addMember);
    $("enter-app").addEventListener("click", enterApp);
    $("workspace-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter") enterApp();
    });

    ["new-kb-btn", "new-kb-btn-2"].forEach((id) => {
      $(id).addEventListener("click", () => {
        if (!state.token || !state.wid) {
          showLogin("");
          return;
        }
        $("kb-error").hidden = true;
        $("kb-name").value = "";
        $("kb-desc").value = "";
        $("kb-dialog").showModal();
      });
    });
    $("cancel-kb").addEventListener("click", () => $("kb-dialog").close());
    $("create-kb").addEventListener("click", createKb);
    $("detail-close").addEventListener("click", () => $("detail-dialog").close());

    $("refresh-btn").addEventListener("click", async () => {
      try {
        if (state.kid) await loadDocs();
        else await loadKbs();
      } catch (err) {
        handleError(err);
      }
    });

    $("choose-file").addEventListener("click", () => $("file-input").click());
    $("file-input").addEventListener("change", () => {
      const file = $("file-input").files[0];
      $("file-name").textContent = file ? file.name : "未选择文件";
      $("upload-btn").disabled = !file || !state.kid || state.uploading;
    });
    $("upload-btn").addEventListener("click", uploadFile);

    $("doc-search").addEventListener("input", renderDocs);
    $("doc-filter").addEventListener("change", renderDocs);

    $("send-btn").addEventListener("click", sendCurrent);
    $("cancel-btn").addEventListener("click", cancelCurrent);
    $("new-chat-btn").addEventListener("click", newChat);
    $("composer-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        sendCurrent();
      }
    });

    $("close-citation").addEventListener("click", () => { $("citation-panel").hidden = true; });
    $("cite-copy").addEventListener("click", () => copyText(state.citationContent));
  }

  async function init() {
    bind();
    // 刷新页面后只有令牌和工作区 ID 还在：先补回身份与工作区列表，才知道能不能显示成员管理
    if (state.token) {
      try {
        const me = await api("/auth/me");
        state.profile = me;
        state.workspaces = me.workspaces || [];
      } catch (err) {
        handleError(err);
      }
    }
    renderWsSwitch();
    updateIdentity();
    setConnection(Boolean(state.token && state.wid));
    renderChatEmpty();
    updateRunningUi();
    if (state.token && state.wid) {
      hideLogin();
      try {
        await boot();
      } catch (err) {
        setConnection(false);
        if (err instanceof ApiError && err.status === 404) {
          showLogin("工作区不存在，或当前身份无权访问。");
        } else {
          handleError(err);
        }
      }
    } else {
      showLogin("");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
