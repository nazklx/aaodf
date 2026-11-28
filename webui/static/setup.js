"use strict";

(() => {
  const host = document.querySelector("#setup-wizard");
  const configUrl = "/aaodf-api/api/config";
  const steps = ["Tracker", "Metadata", "Download client"];
  const secretFields = [
    { key: "announce_url", label: "Tracker announce URL", hint: "Used when creating torrent files for your tracker." },
    { key: "tracker_api_token", label: "Tracker API token", hint: "The token from your tracker account settings." },
    { key: "upload_endpoint", label: "Tracker upload endpoint", hint: "The API endpoint AAODF uses to upload torrents." },
    { key: "tmdb_api_key", label: "TMDB API key", hint: "Optional. Enables richer movie and TV metadata." },
  ];

  let config = null;
  let draft = null;
  let step = 0;
  let saving = false;
  let errorMessage = "";

  const node = (tag, className, text) => {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = text;
    return el;
  };

  async function request(method, body, url = configUrl) {
    const response = await fetch(url, {
      method,
      credentials: "same-origin",
      headers: body === undefined ? { Accept: "application/json" } : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let result = {};
    try { result = await response.json(); } catch (_) { /* report the HTTP status below */ }
    if (!response.ok) throw new Error(result.error || `Request failed (${response.status})`);
    return result;
  }

  function newDraft(current) {
    const client = current.download_client || {};
    return {
      secrets: Object.fromEntries(secretFields.map(({ key }) => [key, ""])),
      musicbrainz_enabled: current.musicbrainz_enabled !== false,
      openlibrary_enabled: current.openlibrary_enabled !== false,
      media_type: current.media_type || "auto",
      metadata_user_agent: current.metadata_user_agent || "",
      client: {
        type: client.type || "",
        url: client.url || "",
        username: client.username || "",
        category: client.category || "",
        tags: client.tags || "",
        save_path: client.save_path || "",
        download_dir: client.download_dir || "",
        password: "",
        password_set: Boolean(client.password_set),
      },
    };
  }

  // ---- settings import / export (shared by the setup wizard and the Settings tab) ----
  const exportUrl = "/aaodf-api/api/config/export";
  const importUrl = "/aaodf-api/api/config/import";

  function reportIo(message, bad) {
    if (!host.hidden) {
      errorMessage = bad ? message : "";
      draw();
      return;
    }
    if (typeof toast === "function") toast(message, bad);
    else if (bad) window.alert(message);
  }

  async function exportSettings(withSecrets) {
    const response = await fetch(`${exportUrl}?secrets=${withSecrets ? 1 : 0}`, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      let result = {};
      try { result = await response.json(); } catch (_) { /* HTTP status below */ }
      throw new Error(result.error || `Export failed (${response.status})`);
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = node("a");
    link.href = url;
    link.download = "aaodf-settings.json";
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }

  async function importSettings(file) {
    if (!file) return;
    if (file.size > 1024 * 1024) throw new Error("That file is too large to be a settings export.");
    let data;
    try { data = JSON.parse(await file.text()); }
    catch (_) { throw new Error("That file is not valid JSON."); }
    await request("POST", data, importUrl);
    window.location.reload();
  }

  // Export / import buttons plus the "include secrets" choice. Returns a list of nodes.
  function ioControls() {
    const secrets = document.createElement("input");
    secrets.type = "checkbox";
    secrets.checked = true;
    const secretsLabel = node("label", "io-secrets");
    secretsLabel.title = "Leave this on to make a complete backup. Turn it off before sharing the file.";
    secretsLabel.append(secrets, "Include API keys and passwords");

    const exportButton = node("button", "btn", "Export settings");
    exportButton.type = "button";
    exportButton.title = "Download the saved settings as a JSON file";
    exportButton.addEventListener("click", () => {
      exportSettings(secrets.checked).catch((error) => reportIo(error.message || "Export failed.", true));
    });

    const picker = document.createElement("input");
    picker.type = "file";
    picker.accept = ".json,application/json";
    picker.hidden = true;
    picker.addEventListener("change", () => {
      const file = picker.files && picker.files[0];
      picker.value = "";
      importSettings(file).catch((error) => reportIo(error.message || "Import failed.", true));
    });
    const importButton = node("button", "btn", "Import settings");
    importButton.type = "button";
    importButton.title = "Load a settings file made with Export. Values in the file replace the saved ones.";
    importButton.addEventListener("click", () => picker.click());

    return [secretsLabel, exportButton, importButton, picker];
  }

  function closeWizard() {
    host.hidden = true;
  }

  function openWizard(current) {
    config = current;
    draft = newDraft(current);
    step = 0;
    saving = false;
    errorMessage = "";
    draw();
    host.hidden = false;
    requestAnimationFrame(() => host.querySelector("input, select, button")?.focus());
  }

  function field(labelText, value, onInput, options = {}) {
    const wrap = node("div", `setup-field${options.wide ? " wide" : ""}`);
    const label = node("label", "", labelText);
    const input = node(options.select ? "select" : "input");
    if (options.select) {
      for (const [optionValue, optionLabel] of options.options) {
        const option = node("option", "", optionLabel);
        option.value = optionValue;
        input.append(option);
      }
    } else {
      input.type = options.type || "text";
      input.autocomplete = options.password ? "new-password" : "off";
      input.placeholder = options.placeholder || "";
    }
    input.value = value || "";
    input.addEventListener("input", () => onInput(input.value));
    input.addEventListener("change", () => onInput(input.value));
    const id = `setup-${options.id || labelText.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`;
    input.id = id;
    label.htmlFor = id;
    wrap.append(label, input);
    if (options.hint) wrap.append(node("small", "", options.hint));
    return wrap;
  }

  function secretField({ key, label, hint }) {
    const saved = Boolean(config.secrets && config.secrets[key]);
    return field(label, draft.secrets[key], (value) => { draft.secrets[key] = value; }, {
      id: key,
      type: "password",
      password: true,
      placeholder: saved ? "Saved — leave blank to keep" : "Enter value",
      hint,
      wide: true,
    });
  }

  function checkbox(labelText, key, description) {
    const label = node("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = Boolean(draft[key]);
    input.addEventListener("change", () => { draft[key] = input.checked; });
    const copy = node("span");
    copy.append(node("strong", "", labelText), node("br"), node("small", "", description));
    label.append(input, copy);
    return label;
  }

  function trackerStep(content) {
    content.append(
      node("p", "setup-help", "Enter the tracker details needed for uploads. Values already saved stay in place when their fields are left blank."),
    );
    const fields = node("div", "setup-fields");
    secretFields.slice(0, 3).forEach((definition) => fields.append(secretField(definition)));
    content.append(fields);
    content.append(node("p", "setup-note", "You can finish setup without these values, but tracker uploads will remain unavailable until the announce URL, API token, and upload endpoint are configured."));
  }

  function metadataStep(content) {
    content.append(node("p", "setup-help", "Choose the metadata sources AAODF should use. TMDB is optional; MusicBrainz and Open Library do not need API keys."));
    const fields = node("div", "setup-fields");
    fields.append(secretField(secretFields[3]));
    fields.append(field("Media type", draft.media_type, (value) => { draft.media_type = value; }, {
      select: true,
      options: [
        ["auto", "Detect automatically"],
        ["video", "Video"],
        ["music", "Music"],
        ["audiobook", "Audiobook"],
        ["book", "Book"],
      ],
    }));
    fields.append(field("Metadata contact / user agent", draft.metadata_user_agent, (value) => { draft.metadata_user_agent = value; }, {
      hint: "MusicBrainz and Open Library ask clients to identify themselves.",
      wide: true,
    }));
    content.append(fields);
    const checks = node("div", "setup-checks");
    checks.append(
      checkbox("Use MusicBrainz", "musicbrainz_enabled", "Look up music releases and cover art."),
      checkbox("Use Open Library", "openlibrary_enabled", "Look up books, audiobooks, and cover art."),
    );
    content.append(checks);
  }

  function clientStep(content) {
    content.append(node("p", "setup-help", "Optional. Connect a local download client so AAODF can add the uploaded torrent for cross-seeding."));
    const fields = node("div", "setup-fields");
    fields.append(field("Download client", draft.client.type, (value) => {
      draft.client.type = value;
      draw();
    }, {
      select: true,
      wide: true,
      options: [
        ["", "Not configured"],
        ["qbittorrent", "qBittorrent"],
        ["transmission", "Transmission"],
      ],
    }));
    if (draft.client.type) {
      fields.append(field("Web/API URL", draft.client.url, (value) => { draft.client.url = value; }, {
        type: "url",
        placeholder: "http://localhost:8080",
        hint: "The download client's Web UI or RPC address.",
      }));
      fields.append(field("Username", draft.client.username, (value) => { draft.client.username = value; }));
      fields.append(field("Password", draft.client.password, (value) => { draft.client.password = value; }, {
        type: "password",
        password: true,
        placeholder: draft.client.password_set ? "Saved — leave blank to keep" : "Enter password",
      }));
      fields.append(field("Category", draft.client.category, (value) => { draft.client.category = value; }));
      fields.append(field("Tags", draft.client.tags, (value) => { draft.client.tags = value; }));
      fields.append(field("qBittorrent save path", draft.client.save_path, (value) => { draft.client.save_path = value; }));
      fields.append(field("Transmission download directory", draft.client.download_dir, (value) => { draft.client.download_dir = value; }));
    } else {
      fields.append(node("p", "setup-note wide", "You can connect a download client later from Settings."));
    }
    content.append(fields);
  }

  function renderStep(content) {
    if (step === 0) trackerStep(content);
    else if (step === 1) metadataStep(content);
    else clientStep(content);
  }

  function finishSetup() {
    if (draft.client.type && !draft.client.url.trim()) {
      errorMessage = "Enter the download client's Web/API URL, or set the client to Not configured.";
      draw();
      return;
    }
    saveSetup();
  }

  async function saveSetup() {
    saving = true;
    errorMessage = "";
    draw();
    const payload = {
      setup_completed: true,
      secrets: draft.secrets,
      musicbrainz_enabled: draft.musicbrainz_enabled,
      openlibrary_enabled: draft.openlibrary_enabled,
      media_type: draft.media_type,
      metadata_user_agent: draft.metadata_user_agent,
      download_client: draft.client.type ? {
        type: draft.client.type,
        url: draft.client.url,
        username: draft.client.username,
        password: draft.client.password,
        category: draft.client.category,
        tags: draft.client.tags,
        save_path: draft.client.save_path,
        download_dir: draft.client.download_dir,
      } : null,
    };
    try {
      await request("PUT", payload);
      closeWizard();
      window.location.reload();
    } catch (error) {
      saving = false;
      errorMessage = error.message || "Could not save setup.";
      draw();
    }
  }

  function draw() {
    const dialog = node("section", "setup-dialog");
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-labelledby", "setup-title");

    const header = node("div", "setup-header");
    const titleBlock = node("div");
    titleBlock.append(node("h2", "", "Set up AAODF"), node("p", "", "Configure tracker, metadata, and download settings."));
    const close = node("button", "btn", "Close");
    close.type = "button";
    close.addEventListener("click", closeWizard);
    header.append(titleBlock, close);
    dialog.append(header);
    dialog.querySelector("h2").id = "setup-title";

    const progress = node("div", "setup-progress");
    steps.forEach((label, index) => {
      const item = node("span", index === step ? "active" : "", `${index + 1}. ${label}`);
      if (index === step) item.setAttribute("aria-current", "step");
      progress.append(item);
    });
    dialog.append(progress);

    const content = node("div");
    renderStep(content);
    dialog.append(content);

    const transfer = node("div", "setup-io");
    transfer.append(node("small", "", "Already have a settings file? Import it to skip setup. Export saves the settings stored on the server (not unsaved wizard entries)."));
    const transferButtons = node("div", "setup-io");
    transferButtons.style.cssText = "border:0;margin:0;padding:0";
    transferButtons.append(...ioControls());
    transfer.append(transferButtons);
    dialog.append(transfer);

    const error = node("p", "setup-error", errorMessage);
    error.setAttribute("role", "alert");
    dialog.append(error);

    const actions = node("div", "setup-actions");
    const later = node("button", "btn", "Set up later");
    later.type = "button";
    later.addEventListener("click", closeWizard);
    actions.append(later, node("span", "grow"));
    if (step > 0) {
      const back = node("button", "btn", "Back");
      back.type = "button";
      back.disabled = saving;
      back.addEventListener("click", () => { step -= 1; errorMessage = ""; draw(); });
      actions.append(back);
    }
    const next = node("button", "btn primary", saving ? "Saving…" : step === steps.length - 1 ? "Save and finish" : "Next");
    next.type = "button";
    next.disabled = saving;
    next.addEventListener("click", () => {
      if (step < steps.length - 1) {
        step += 1;
        errorMessage = "";
        draw();
      } else finishSetup();
    });
    actions.append(next);
    dialog.append(actions);
    host.replaceChildren(dialog);
  }

  window.launchAaodfSetupWizard = async () => {
    try {
      openWizard(await request("GET"));
    } catch (error) {
      errorMessage = error.message || "Could not load settings.";
      const message = node("section", "setup-dialog");
      message.append(node("h2", "", "Could not open setup"), node("p", "setup-error", errorMessage));
      const close = node("button", "btn", "Close");
      close.addEventListener("click", closeWizard);
      message.append(close);
      host.replaceChildren(message);
      host.hidden = false;
    }
  };

  host.addEventListener("click", (event) => {
    if (event.target === host) closeWizard();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !host.hidden) closeWizard();
  });

  function installSettingsButton() {
    const panel = document.querySelector("#tab-settings .panel.form");
    if (!panel || panel.querySelector("[data-setup-launcher]")) return;
    const row = node("div", "setup-launcher");
    const button = node("button", "btn", "Run setup wizard");
    button.type = "button";
    button.dataset.setupLauncher = "true";
    button.addEventListener("click", () => window.launchAaodfSetupWizard());
    row.append(...ioControls(), button);
    const heading = panel.querySelector("h2");
    if (heading) heading.after(row);
    else panel.prepend(row);
  }

  const settings = document.querySelector("#tab-settings");
  if (settings && window.MutationObserver) {
    new MutationObserver(installSettingsButton).observe(settings, { childList: true, subtree: true });
  }
  installSettingsButton();

  request("GET").then((current) => {
    if (!current.setup_completed) openWizard(current);
  }).catch((error) => {
    console.warn("Could not check AAODF setup status:", error);
  });
})();
