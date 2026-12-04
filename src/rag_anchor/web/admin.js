(() => {
  "use strict";

  const TOKEN_KEY = "rag_anchor_admin_token";
  const LOGIN_PATH = "/api/v1/auth/login";
  const BOOTSTRAP_PATH = "/api/v1/auth/bootstrap";
  const LOGOUT_PATH = "/api/v1/auth/logout";
  const ME_PATH = "/api/v1/auth/me";
  const KB_PATH = "/api/v1/admin/knowledge-bases";
  const TIMEOUT_MS = 15000;

  const loginPanel = document.getElementById("login-panel");
  const consolePanel = document.getElementById("console-panel");
  const loginForm = document.getElementById("login-form");
  const usernameInput = document.getElementById("username");
  const passwordInput = document.getElementById("password");
  const bootstrapButton = document.getElementById("bootstrap-button");
  const loginStatus = document.getElementById("login-status");
  const consoleStatus = document.getElementById("console-status");
  const signedInAs = document.getElementById("signed-in-as");
  const logoutButton = document.getElementById("logout-button");
  const kbList = document.getElementById("kb-list");
  const docList = document.getElementById("doc-list");
  const docsHint = document.getElementById("docs-hint");
  const chunkList = document.getElementById("chunk-list");
  const chunkHint = document.getElementById("chunk-hint");
  const jobStatus = document.getElementById("job-status");

  function getToken() {
    try {
      return sessionStorage.getItem(TOKEN_KEY) || "";
    } catch (_error) {
      return "";
    }
  }

  function setToken(token) {
    try {
      if (token) {
        sessionStorage.setItem(TOKEN_KEY, token);
      } else {
        sessionStorage.removeItem(TOKEN_KEY);
      }
    } catch (_error) {
      // Ignore storage failures; UI will fall back to login.
    }
  }

  function showMessage(el, kind, message) {
    el.hidden = false;
    el.dataset.kind = kind;
    el.textContent = message;
  }

  function hideMessage(el) {
    el.hidden = true;
    el.textContent = "";
    delete el.dataset.kind;
  }

  function showLogin() {
    loginPanel.hidden = false;
    consolePanel.hidden = true;
    kbList.textContent = "";
    docList.textContent = "";
    chunkList.textContent = "";
    signedInAs.textContent = "";
    docsHint.textContent = "Select a knowledge base to load documents.";
    chunkHint.textContent = "Select a document to inspect revisions and chunks.";
    jobStatus.textContent = "No reindex job yet.";
    hideMessage(consoleStatus);
  }

  function showConsole() {
    loginPanel.hidden = true;
    consolePanel.hidden = false;
    hideMessage(loginStatus);
  }

  async function api(path, options) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
    try {
      const response = await fetch(path, {
        ...options,
        signal: controller.signal,
        headers: {
          "Content-Type": "application/json",
          ...(options && options.headers ? options.headers : {}),
        },
      });
      const payload = await response.json().catch(() => null);
      return { response, payload };
    } finally {
      clearTimeout(timer);
    }
  }

  function authHeaders() {
    const token = getToken();
    return token ? { Authorization: "Bearer " + token } : {};
  }

  async function authenticate(path) {
    hideMessage(loginStatus);
    const username = usernameInput.value.trim();
    const password = passwordInput.value;
    if (!username || !password) {
      showMessage(loginStatus, "error", "Username and password are required.");
      return;
    }
    const { response, payload } = await api(path, {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    if (!response.ok || !payload || !payload.data || !payload.data.token) {
      const msg =
        (payload && payload.msg) ||
        "Authentication failed (" + response.status + ").";
      showMessage(loginStatus, "error", msg);
      return;
    }
    setToken(payload.data.token);
    passwordInput.value = "";
    await enterConsole(payload.data.username || username);
  }

  async function enterConsole(usernameHint) {
    showConsole();
    const me = await api(ME_PATH, { method: "GET", headers: authHeaders() });
    if (!me.response.ok) {
      setToken("");
      showLogin();
      showMessage(loginStatus, "error", "Session expired. Please sign in again.");
      return;
    }
    const username =
      (me.payload && me.payload.data && me.payload.data.username) ||
      usernameHint ||
      "admin";
    signedInAs.textContent = "Signed in as " + username;
    await loadKnowledgeBases();
  }

  function clearChunks() {
    chunkList.textContent = "";
    chunkHint.textContent = "Select a document to inspect revisions and chunks.";
  }

  async function loadDocumentDetail(documentId) {
    chunkList.textContent = "";
    chunkHint.textContent = "Loading document " + documentId + "…";
    const { response, payload } = await api(
      "/api/v1/admin/documents/" + encodeURIComponent(documentId),
      { method: "GET", headers: authHeaders() }
    );
    if (!response.ok) {
      chunkHint.textContent =
        "Failed to load document detail (" + response.status + ").";
      return;
    }
    const detail = (payload && payload.data) || {};
    const revisions = detail.revisions || [];
    const activeId =
      (detail.document && detail.document.active_revision_id) || null;
    if (!revisions.length) {
      chunkHint.textContent = "Document " + documentId + " has no revisions.";
      return;
    }
    const picker = document.createElement("li");
    const title = document.createElement("p");
    title.className = "kb-title";
    title.textContent = "Revisions for " + documentId;
    picker.appendChild(title);
    const meta = document.createElement("p");
    meta.className = "kb-meta";
    meta.textContent =
      "active_index=" + (detail.active_index_status || "none");
    picker.appendChild(meta);
    const actions = document.createElement("div");
    actions.className = "actions";
    for (const rev of revisions) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent =
        (activeId === rev.id ? "active " : "") +
        rev.status +
        " · " +
        rev.chunk_count +
        " chunks";
      button.addEventListener("click", () => {
        renderChunks(rev.id).catch(() => {
          chunkHint.textContent = "Network error loading chunks.";
        });
      });
      actions.appendChild(button);
    }
    picker.appendChild(actions);
    picker.dataset.role = "revision-picker";
    chunkList.appendChild(picker);
    const target =
      activeId || revisions[revisions.length - 1].id;
    await renderChunks(target);
  }

  async function renderChunks(revisionId) {
    // Keep the revision picker row; replace only chunk rows.
    const preserved = [];
    for (const node of Array.from(chunkList.children)) {
      if (node.dataset && node.dataset.role === "revision-picker") {
        preserved.push(node);
      }
    }
    chunkList.textContent = "";
    for (const node of preserved) {
      chunkList.appendChild(node);
    }
    chunkHint.textContent = "Loading chunks for revision " + revisionId + "…";
    const { response, payload } = await api(
      "/api/v1/admin/revisions/" +
        encodeURIComponent(revisionId) +
        "/chunks?limit=50&offset=0",
      { method: "GET", headers: authHeaders() }
    );
    if (!response.ok) {
      chunkHint.textContent =
        "Failed to load chunks (" + response.status + ").";
      return;
    }
    const page = (payload && payload.data) || {};
    const items = page.items || [];
    chunkHint.textContent =
      "Revision " +
      revisionId +
      " · showing " +
      items.length +
      " of " +
      (page.total || 0) +
      " chunk(s).";
    for (const item of items) {
      const li = document.createElement("li");
      const title = document.createElement("p");
      title.className = "kb-title";
      title.textContent = "chunk #" + item.position + " · " + item.id;
      li.appendChild(title);
      const meta = document.createElement("p");
      meta.className = "kb-meta";
      meta.textContent =
        "tokens=" +
        item.token_count +
        " · metadata=" +
        JSON.stringify(item.metadata || {});
      li.appendChild(meta);
      const body = document.createElement("pre");
      body.className = "chunk-body";
      body.textContent = item.content || "";
      li.appendChild(body);
      chunkList.appendChild(li);
    }
  }

  async function loadDocuments(knowledgeBaseId) {
    docList.textContent = "";
    clearChunks();
    docsHint.textContent = "Loading documents for " + knowledgeBaseId + "…";
    const { response, payload } = await api(
      KB_PATH + "/" + encodeURIComponent(knowledgeBaseId) + "/documents",
      { method: "GET", headers: authHeaders() }
    );
    if (!response.ok) {
      docsHint.textContent =
        "Failed to load documents (" + response.status + ").";
      return;
    }
    const items = (payload && payload.data) || [];
    if (!items.length) {
      docsHint.textContent = "No documents in " + knowledgeBaseId + ".";
      return;
    }
    docsHint.textContent =
      items.length + " document(s) in " + knowledgeBaseId + ".";
    for (const item of items) {
      const li = document.createElement("li");
      const title = document.createElement("p");
      title.className = "kb-title";
      title.textContent = item.title || item.id;
      li.appendChild(title);
      const meta = document.createElement("p");
      meta.className = "kb-meta";
      meta.textContent =
        "id=" +
        item.id +
        " · revision=" +
        (item.active_revision_status || "none") +
        " · " +
        item.source_type;
      li.appendChild(meta);
      const actions = document.createElement("div");
      actions.className = "actions";
      const openDetail = document.createElement("button");
      openDetail.type = "button";
      openDetail.textContent = "View chunks";
      openDetail.addEventListener("click", () => {
        loadDocumentDetail(item.id).catch(() => {
          chunkHint.textContent = "Network error loading document detail.";
        });
      });
      actions.appendChild(openDetail);
      li.appendChild(actions);
      docList.appendChild(li);
    }
  }

  async function reindexKnowledgeBase(knowledgeBaseId) {
    jobStatus.textContent = "Enqueueing reindex for " + knowledgeBaseId + "…";
    const accepted = await api(
      KB_PATH + "/" + encodeURIComponent(knowledgeBaseId) + "/reindex",
      { method: "POST", headers: authHeaders() }
    );
    if (!accepted.response.ok || !accepted.payload || !accepted.payload.data) {
      jobStatus.textContent =
        "Reindex failed to enqueue (" + accepted.response.status + ").";
      return;
    }
    const jobId = accepted.payload.data.id;
    jobStatus.textContent =
      "Job " + jobId + " status=" + accepted.payload.data.status;
    const status = await api("/api/v1/admin/jobs/" + encodeURIComponent(jobId), {
      method: "GET",
      headers: authHeaders(),
    });
    if (status.response.ok && status.payload && status.payload.data) {
      const job = status.payload.data;
      jobStatus.textContent =
        "Job " +
        job.id +
        " · " +
        job.kind +
        " · status=" +
        job.status +
        (job.error_message ? " · " + job.error_message : "");
    }
  }

  async function loadKnowledgeBases() {
    hideMessage(consoleStatus);
    kbList.textContent = "";
    const { response, payload } = await api(KB_PATH, {
      method: "GET",
      headers: authHeaders(),
    });
    if (!response.ok) {
      showMessage(
        consoleStatus,
        "error",
        "Failed to load knowledge bases (" + response.status + ")."
      );
      if (response.status === 401) {
        setToken("");
        showLogin();
      }
      return;
    }
    const items = (payload && payload.data) || [];
    if (!items.length) {
      showMessage(consoleStatus, "ok", "No knowledge bases yet.");
      return;
    }
    for (const item of items) {
      const li = document.createElement("li");
      const title = document.createElement("p");
      title.className = "kb-title";
      title.textContent = item.name + " (" + item.id + ")";
      li.appendChild(title);
      const meta = document.createElement("p");
      meta.className = "kb-meta";
      meta.textContent =
        "status=" +
        item.status +
        " · documents=" +
        item.document_count +
        " · active_index=" +
        (item.active_index_version_id || "none");
      li.appendChild(meta);

      const actions = document.createElement("div");
      actions.className = "actions";
      const openDocs = document.createElement("button");
      openDocs.type = "button";
      openDocs.textContent = "Documents";
      openDocs.addEventListener("click", () => {
        loadDocuments(item.id).catch(() => {
          docsHint.textContent = "Network error loading documents.";
        });
      });
      actions.appendChild(openDocs);
      const reindex = document.createElement("button");
      reindex.type = "button";
      reindex.textContent = "Reindex";
      reindex.addEventListener("click", () => {
        reindexKnowledgeBase(item.id).catch(() => {
          jobStatus.textContent = "Network error during reindex.";
        });
      });
      actions.appendChild(reindex);
      li.appendChild(actions);
      kbList.appendChild(li);
    }
  }

  loginForm.addEventListener("submit", (event) => {
    event.preventDefault();
    authenticate(LOGIN_PATH).catch(() => {
      showMessage(loginStatus, "error", "Network error during login.");
    });
  });

  bootstrapButton.addEventListener("click", () => {
    authenticate(BOOTSTRAP_PATH).catch(() => {
      showMessage(loginStatus, "error", "Network error during bootstrap.");
    });
  });

  logoutButton.addEventListener("click", () => {
    const token = getToken();
    const finish = () => {
      setToken("");
      showLogin();
      showMessage(loginStatus, "ok", "Signed out.");
    };
    if (!token) {
      finish();
      return;
    }
    api(LOGOUT_PATH, { method: "POST", headers: authHeaders() })
      .catch(() => null)
      .finally(finish);
  });

  if (getToken()) {
    enterConsole("").catch(() => {
      setToken("");
      showLogin();
    });
  } else {
    showLogin();
  }
})();
