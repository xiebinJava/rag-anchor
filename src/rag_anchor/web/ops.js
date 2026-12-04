(() => {
  "use strict";

  const TOKEN_KEY = "rag_anchor_admin_token";
  const LOGIN_PATH = "/api/v1/auth/login";
  const LOGOUT_PATH = "/api/v1/auth/logout";
  const ME_PATH = "/api/v1/auth/me";
  const OPS_PATH = "/api/v1/admin/ops/status";
  const TIMEOUT_MS = 15000;

  const loginPanel = document.getElementById("login-panel");
  const statusPanel = document.getElementById("status-panel");
  const loginForm = document.getElementById("login-form");
  const usernameInput = document.getElementById("username");
  const passwordInput = document.getElementById("password");
  const loginStatus = document.getElementById("login-status");
  const statusMessage = document.getElementById("status-message");
  const signedInAs = document.getElementById("signed-in-as");
  const logoutButton = document.getElementById("logout-button");
  const refreshButton = document.getElementById("refresh-button");
  const overview = document.getElementById("overview");
  const workerList = document.getElementById("worker-list");
  const jobList = document.getElementById("job-list");
  const syncList = document.getElementById("sync-list");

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
    statusPanel.hidden = true;
    clearLists();
    overview.textContent = "Sign in to load ops status.";
  }

  function showStatus(username) {
    loginPanel.hidden = true;
    statusPanel.hidden = false;
    hideMessage(loginStatus);
    signedInAs.textContent = username ? "Signed in as " + username : "Signed in";
  }

  function authHeaders() {
    const token = getToken();
    return token ? { Authorization: "Bearer " + token } : {};
  }

  async function api(path, options) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
    try {
      const response = await fetch(path, {
        ...options,
        signal: controller.signal,
        headers: {
          Accept: "application/json",
          ...(options && options.headers ? options.headers : {}),
        },
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (_error) {
        payload = null;
      }
      return { response, payload };
    } finally {
      clearTimeout(timer);
    }
  }

  function clearLists() {
    while (workerList.firstChild) {
      workerList.removeChild(workerList.firstChild);
    }
    while (jobList.firstChild) {
      jobList.removeChild(jobList.firstChild);
    }
    while (syncList.firstChild) {
      syncList.removeChild(syncList.firstChild);
    }
  }

  function appendItem(list, title, detail) {
    const li = document.createElement("li");
    const titleEl = document.createElement("p");
    titleEl.className = "title";
    titleEl.textContent = title;
    const detailEl = document.createElement("p");
    detailEl.className = "detail";
    detailEl.textContent = detail;
    li.appendChild(titleEl);
    li.appendChild(detailEl);
    list.appendChild(li);
  }

  async function loadMe() {
    const { response, payload } = await api(ME_PATH, { headers: authHeaders() });
    if (!response.ok || !payload || !payload.data) {
      setToken("");
      showLogin();
      showMessage(loginStatus, "error", "Session expired. Please sign in again.");
      return null;
    }
    return payload.data;
  }

  async function loadOpsStatus() {
    hideMessage(statusMessage);
    const { response, payload } = await api(OPS_PATH, { headers: authHeaders() });
    if (response.status === 401) {
      setToken("");
      showLogin();
      showMessage(loginStatus, "error", "Authentication required for ops data.");
      return;
    }
    if (!response.ok || !payload || !payload.data) {
      showMessage(
        statusMessage,
        "error",
        (payload && payload.msg) || "Failed to load ops status."
      );
      return;
    }
    const data = payload.data;
    const ready = data.ready || {};
    overview.textContent =
      "db_ok=" +
      String(data.db_ok) +
      " · ready=" +
      String(ready.status || "unknown") +
      " (code=" +
      String(ready.code != null ? ready.code : "?") +
      ", http=" +
      String(ready.http_status != null ? ready.http_status : "?") +
      ")" +
      " · workers=" +
      (data.workers ? data.workers.length : 0) +
      " · generated_at=" +
      (data.generated_at || "");
    clearLists();
    if (!data.workers || data.workers.length === 0) {
      appendItem(workerList, "No workers", "No heartbeat rows yet.");
    } else {
      data.workers.forEach((worker) => {
        appendItem(
          workerList,
          worker.worker_id + (worker.stale ? " (stale)" : " (fresh)"),
          "updated_at=" + worker.updated_at
        );
      });
    }
    if (!data.recent_jobs || data.recent_jobs.length === 0) {
      appendItem(jobList, "No recent jobs", "Queue is empty.");
    } else {
      data.recent_jobs.forEach((job) => {
        appendItem(
          jobList,
          job.kind + " · " + job.status,
          "id=" +
            job.id +
            " · kb=" +
            job.knowledge_base_id +
            " · attempt=" +
            job.attempt +
            (job.error_message ? " · error=" + job.error_message : "")
        );
      });
    }
    if (!data.recent_sync_runs || data.recent_sync_runs.length === 0) {
      appendItem(syncList, "No recent sync runs", "No sync activity yet.");
    } else {
      data.recent_sync_runs.forEach((run) => {
        appendItem(
          syncList,
          run.status + " · " + run.knowledge_base_id,
          "id=" +
            run.id +
            " · binding=" +
            run.binding_id +
            " · ok=" +
            run.success_count +
            " fail=" +
            run.fail_count
        );
      });
    }
  }

  async function onLogin(event) {
    event.preventDefault();
    hideMessage(loginStatus);
    const username = usernameInput.value.trim();
    const password = passwordInput.value;
    if (!username || !password) {
      showMessage(loginStatus, "error", "Username and password are required.");
      return;
    }
    const { response, payload } = await api(LOGIN_PATH, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    if (!response.ok || !payload || !payload.data || !payload.data.token) {
      const msg = (payload && payload.msg) || "Login failed.";
      showMessage(loginStatus, "error", msg);
      return;
    }
    setToken(payload.data.token);
    passwordInput.value = "";
    showStatus(username);
    await loadOpsStatus();
  }

  async function onLogout() {
    const token = getToken();
    if (token) {
      await api(LOGOUT_PATH, {
        method: "POST",
        headers: authHeaders(),
      });
    }
    setToken("");
    showLogin();
    showMessage(loginStatus, "ok", "Signed out.");
  }

  async function boot() {
    const token = getToken();
    if (!token) {
      showLogin();
      return;
    }
    const me = await loadMe();
    if (!me) {
      return;
    }
    showStatus(me.username || "");
    await loadOpsStatus();
  }

  loginForm.addEventListener("submit", (event) => {
    onLogin(event).catch(() => {
      showMessage(loginStatus, "error", "Network error during login.");
    });
  });
  logoutButton.addEventListener("click", () => {
    onLogout().catch(() => {
      setToken("");
      showLogin();
    });
  });
  refreshButton.addEventListener("click", () => {
    loadOpsStatus().catch(() => {
      showMessage(statusMessage, "error", "Network error while refreshing.");
    });
  });

  boot().catch(() => {
    showLogin();
  });
})();
