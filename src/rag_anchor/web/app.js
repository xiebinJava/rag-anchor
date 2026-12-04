(() => {
  "use strict";

  const QUERY_PATH = "/api/v1/query";
  const TIMEOUT_MS = 15000;

  const form = document.getElementById("query-form");
  const questionInput = document.getElementById("question");
  const topKInput = document.getElementById("top-k");
  const submitButton = document.getElementById("submit");
  const statusEl = document.getElementById("status");
  const resultEl = document.getElementById("result");
  const resultTitle = document.getElementById("result-title");
  const answerEl = document.getElementById("answer");
  const citationsWrap = document.getElementById("citations-wrap");
  const citationsEl = document.getElementById("citations");

  let inFlight = false;

  function showStatus(kind, message) {
    statusEl.hidden = false;
    statusEl.dataset.kind = kind;
    statusEl.textContent = message;
  }

  function hideStatus() {
    statusEl.hidden = true;
    statusEl.textContent = "";
    delete statusEl.dataset.kind;
  }

  function hideResult() {
    resultEl.hidden = true;
    answerEl.textContent = "";
    citationsEl.textContent = "";
    citationsWrap.hidden = true;
  }

  function isHttpUrl(value) {
    try {
      const parsed = new URL(value);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (_error) {
      return false;
    }
  }

  function appendText(parent, text, className) {
    const node = document.createElement(className ? "p" : "span");
    if (className) {
      node.className = className;
    }
    node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  function renderCitations(citations) {
    citationsEl.textContent = "";
    if (!Array.isArray(citations) || citations.length === 0) {
      citationsWrap.hidden = true;
      return;
    }
    citationsWrap.hidden = false;
    for (const citation of citations) {
      const item = document.createElement("li");

      const title = document.createElement("p");
      title.className = "citation-title";
      title.textContent = citation.title || citation.document_id || "Untitled";
      item.appendChild(title);

      const meta = document.createElement("p");
      meta.className = "citation-meta";
      const source = citation.source_url || citation.document_id || "";
      if (isHttpUrl(source)) {
        meta.appendChild(document.createTextNode("Source: "));
        const link = document.createElement("a");
        link.href = source;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = source;
        meta.appendChild(link);
      } else {
        meta.textContent = "Source: " + source;
      }
      item.appendChild(meta);

      if (citation.snippet) {
        appendText(item, citation.snippet, "citation-snippet");
      }
      citationsEl.appendChild(item);
    }
  }

  function statusForHttp(status, payload) {
    if (status === 422) {
      return {
        kind: "validation",
        message: "Request validation failed (422). Check the question and top_k.",
      };
    }
    if (status === 409) {
      return {
        kind: "not_ready",
        message:
          (payload && payload.msg) ||
          "Knowledge index is not ready (409). Publish an active index first.",
      };
    }
    if (status === 503 || status === 502) {
      return {
        kind: "unavailable",
        message:
          (payload && payload.msg) ||
          "Service unavailable (" + status + "). Try again later.",
      };
    }
    return {
      kind: "error",
      message:
        (payload && payload.msg) ||
        "Query failed with HTTP " + status + ".",
    };
  }

  async function runQuery(question, topK) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), TIMEOUT_MS);
    try {
      const response = await fetch(QUERY_PATH, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ question, top_k: topK }),
        signal: controller.signal,
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (_error) {
        payload = null;
      }
      return { response, payload };
    } finally {
      window.clearTimeout(timer);
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (inFlight) {
      return;
    }

    const question = questionInput.value.trim();
    const topK = Number(topKInput.value || 3);
    if (!question) {
      hideResult();
      showStatus("validation", "Question must contain non-whitespace text.");
      return;
    }

    inFlight = true;
    submitButton.disabled = true;
    hideResult();
    showStatus("loading", "Looking up an answer…");

    try {
      const { response, payload } = await runQuery(question, topK);
      if (!response.ok) {
        hideResult();
        const mapped = statusForHttp(response.status, payload);
        showStatus(mapped.kind, mapped.message);
        return;
      }

      const data = payload && payload.data ? payload.data : null;
      if (!data) {
        hideResult();
        showStatus("error", "Unexpected response from the query API.");
        return;
      }

      if (data.no_answer) {
        hideResult();
        showStatus(
          "no_answer",
          "No grounded answer found for this question. This is not a service failure."
        );
        return;
      }

      hideStatus();
      resultEl.hidden = false;
      resultTitle.textContent = "Answer";
      answerEl.textContent = data.answer || "";
      renderCitations(data.citations || []);
      showStatus("success", "Answer ready.");
    } catch (error) {
      hideResult();
      if (error && error.name === "AbortError") {
        showStatus(
          "error",
          "The request timed out after " + TIMEOUT_MS / 1000 + " seconds."
        );
      } else {
        showStatus("error", "Network or browser error while querying.");
      }
    } finally {
      inFlight = false;
      submitButton.disabled = false;
    }
  });
})();
