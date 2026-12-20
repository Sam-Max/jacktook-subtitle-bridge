import { useCallback, useEffect, useState } from "react";

const REFRESH_MS = 2000;
const TICK_MS = 500;
const OPERATIONS = ["probe", "extract", "translate"];

function formatDuration(ms) {
  if (ms == null || Number.isNaN(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(ms < 10000 ? 1 : 0)} s`;
  const minutes = Math.floor(ms / 60000);
  const seconds = Math.round((ms % 60000) / 1000);
  return `${minutes}m ${seconds}s`;
}

function formatUptime(seconds) {
  if (seconds == null) return "—";
  const total = Math.floor(seconds);
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const parts = [];
  if (days) parts.push(`${days}d`);
  if (hours) parts.push(`${hours}h`);
  if (minutes) parts.push(`${minutes}m`);
  if (!days && !hours) parts.push(`${secs}s`);
  return parts.join(" ");
}

function formatAge(seconds) {
  if (seconds == null) return "—";
  return `${formatDuration(seconds * 1000)} ago`;
}

function formatBytes(bytes) {
  if (bytes == null) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatClock(unixSeconds) {
  if (unixSeconds == null) return "—";
  return new Date(unixSeconds * 1000).toLocaleTimeString([], { hour12: false });
}

function formatStage(stage) {
  if (!stage) return "";
  const labels = {
    "checking-cache": "Checking cache",
    probing: "Probing",
    extracting: "Extracting",
    translating: "Translating",
    "cached": "Cached",
    done: "Done",
  };
  return labels[stage] || stage;
}

function ProgressCell({ job }) {
  const value = job.progress == null ? null : Math.max(0, Math.min(100, Number(job.progress)));
  const stage = formatStage(job.stage);
  if (value == null) {
    return <span className="details">{stage || "—"}</span>;
  }
  return (
    <div className="progress-cell">
      <div className="progress-bar" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(value)}>
        <div className="progress-fill" style={{ width: `${value}%` }} />
      </div>
      <span className="progress-label">
        {Math.round(value)}%{stage ? ` · ${stage}` : ""}
      </span>
    </div>
  );
}

function jobDetails(job) {
  const parts = [];
  if (job.track_index != null) parts.push(`track ${job.track_index}`);
  if (job.format) parts.push(job.format.toUpperCase());
  if (job.cache_hint === true) parts.push("cache hints");
  if (job.target_language) {
    const source = job.source_language ? `${job.source_language} → ` : "";
    parts.push(`${source}${job.target_language}`);
  }
  if (job.characters != null) parts.push(`${job.characters.toLocaleString()} chars`);
  return parts.join(" · ") || "—";
}

function useStatus() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(false);
  const [updatedAt, setUpdatedAt] = useState(null);
  const [loading, setLoading] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const response = await fetch("/api/status", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setData(await response.json());
      setError(false);
      setUpdatedAt(Date.now() / 1000);
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
    const interval = setInterval(refresh, REFRESH_MS);
    return () => clearInterval(interval);
  }, [refresh]);

  return { data, error, updatedAt, loading, refresh };
}

function useNow() {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const interval = setInterval(() => setNow(Date.now() / 1000), TICK_MS);
    return () => clearInterval(interval);
  }, []);
  return now;
}

function Pill({ tone, children }) {
  return <span className={`pill ${tone || ""}`.trim()}>{children}</span>;
}

function DotPill({ tone, children }) {
  return (
    <span className={`pill ${tone || ""}`.trim()}>
      <span className="dot" />
      {children}
    </span>
  );
}

function BoolPill({ value, okText, badText, badTone }) {
  return (
    <Pill tone={value ? "ok" : badTone || "warn"}>
      {value ? okText : badText}
    </Pill>
  );
}

function ServiceCard({ service }) {
  const tools = service.tools || {};
  return (
    <div className="card">
      <h2>Service</h2>
      <div className="kv">
        <span>Status</span>
        <Pill tone="ok"><span className="dot" />Online</Pill>
      </div>
      <div className="kv"><span>Uptime</span><span>{formatUptime(service.uptime_seconds)}</span></div>
      <div className="kv">
        <span>ffprobe</span>
        <BoolPill value={tools.ffprobe} okText="Available" badText="Missing" badTone="bad" />
      </div>
      <div className="kv">
        <span>ffmpeg</span>
        <BoolPill value={tools.ffmpeg} okText="Available" badText="Missing" badTone="bad" />
      </div>
      <div className="kv">
        <span>DeepL translation</span>
        <BoolPill
          value={service.translation_configured}
          okText="DeepL configured"
          badText="Not configured"
          badTone="warn"
        />
      </div>
      <div className="kv">
        <span>Bearer token</span>
        <span className={service.auth_required ? "" : "warn-text"}>
          {service.auth_required ? "Required" : "Disabled (LAN only)"}
        </span>
      </div>
      <div className="kv"><span>Version</span><span>{service.version || "—"}</span></div>
    </div>
  );
}

function TasksCard({ service, jobs }) {
  const timeouts = service.timeouts || {};
  const counters = jobs.counters || {};
  const activeCount = (jobs.active || []).length;
  const recentCount = (jobs.recent || []).length;
  return (
    <div className="card">
      <h2>Tasks</h2>
      <div className="metric-big">{activeCount}</div>
      <div className="kv"><span>Running now</span><span>{recentCount} recent</span></div>
      <div className="kv"><span>Probe timeout</span><span>{timeouts.probe_seconds ?? "—"} s</span></div>
      <div className="kv"><span>Extract timeout</span><span>{timeouts.extract_seconds ?? "—"} s</span></div>
      <div className="kv"><span>Translate timeout</span><span>{timeouts.translate_seconds ?? "—"} s</span></div>
      <div className="kv">
        <span>History</span>
        <span>
          SQLite · last {(service.history && service.history.limit) ?? "—"}
        </span>
      </div>
      <div className="counters">
        {OPERATIONS.map((operation) => {
          const values = counters[operation] || { total: 0, succeeded: 0, failed: 0 };
          return (
            <div className="counter-row" key={operation}>
              <strong>{operation}</strong>
              <span className="counter-nums">
                {values.total} total · {values.succeeded} ok · {values.failed} failed
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function CacheCard({ cache }) {
  return (
    <div className="card">
      <h2>Subtitle cache</h2>
      <div className="metric-big">{cache.entries ?? 0}</div>
      <div className="kv"><span>Cached subtitles</span><span>{formatBytes(cache.bytes)}</span></div>
      <div className="kv"><span>TTL</span><span>{cache.ttl_hours != null ? `${cache.ttl_hours} h` : "—"}</span></div>
      <div className="kv">
        <span>Newest entry</span>
        <span>{cache.newest_age_seconds != null ? formatAge(cache.newest_age_seconds) : "—"}</span>
      </div>
    </div>
  );
}

function ActiveTable({ active, now }) {
  return (
    <section className="panel" aria-labelledby="active-title">
      <div className="panel-head">
        <h2 id="active-title">Running tasks</h2>
        <span className="hint">Executing right now on the bridge</span>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Task</th>
              <th>Operation</th>
              <th>File</th>
              <th>Details</th>
              <th>Progress</th>
              <th>Started</th>
              <th className="num">Elapsed</th>
            </tr>
          </thead>
          <tbody>
            {active.map((job) => (
              <tr key={job.id}>
                <td className="mono">{job.id}</td>
                <td className="op">{job.operation}</td>
                <td className="file" title={job.filename || ""}>{job.filename || "—"}</td>
                <td className="details">{jobDetails(job)}</td>
                <td className="progress-td"><ProgressCell job={job} /></td>
                <td>{formatClock(job.started_at)}</td>
                <td className="num">
                  {formatDuration(Math.max(0, (now - job.started_at) * 1000))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {active.length === 0 && (
          <div className="empty">No tasks are running right now.</div>
        )}
      </div>
    </section>
  );
}

function StatusBadge({ status }) {
  if (status === "completed") return <Pill tone="ok">Completed</Pill>;
  if (status === "failed") return <Pill tone="bad">Failed</Pill>;
  return <Pill tone="running">Running</Pill>;
}

const RECENT_PAGE_SIZES = [5, 10, 25, 50];

function RecentTable({ recent, onClear, clearing }) {
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(5);
  const total = recent.length;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  useEffect(() => {
    setPage((current) => Math.min(current, totalPages - 1));
  }, [totalPages]);

  const safePage = Math.min(page, totalPages - 1);
  const start = safePage * pageSize;
  const visible = recent.slice(start, start + pageSize);

  const goPrevious = () => setPage(Math.max(0, safePage - 1));
  const goNext = () => setPage(Math.min(totalPages - 1, safePage + 1));

  return (
    <section className="panel" aria-labelledby="recent-title">
      <div className="panel-head">
        <h2 id="recent-title">Recent tasks</h2>
        <div className="panel-head-right">
          <span className="hint">
            Last completed and failed operations · {total} total
          </span>
          <button
            type="button"
            className="refresh page-button danger"
            onClick={onClear}
            disabled={clearing || total === 0}
          >
            {clearing ? "Clearing…" : "Clear history"}
          </button>
          <div className="pagination" aria-label="Recent tasks pagination">
            <label className="page-size">
              <span>Per page</span>
              <select
                value={pageSize}
                onChange={(event) => {
                  setPageSize(Number(event.target.value));
                  setPage(0);
                }}
              >
                {RECENT_PAGE_SIZES.map((size) => (
                  <option key={size} value={size}>{size}</option>
                ))}
              </select>
            </label>
            <button
              type="button"
              className="refresh page-button"
              onClick={goPrevious}
              disabled={safePage <= 0}
              aria-label="Previous page"
            >
              Previous
            </button>
            <span className="page-indicator">
              Page {total === 0 ? 1 : safePage + 1} / {total === 0 ? 1 : totalPages}
            </span>
            <button
              type="button"
              className="refresh page-button"
              onClick={goNext}
              disabled={safePage >= totalPages - 1}
              aria-label="Next page"
            >
              Next
            </button>
          </div>
        </div>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Task</th>
              <th>Operation</th>
              <th>File</th>
              <th>Status</th>
              <th>Details</th>
              <th>Finished</th>
              <th className="num">Duration</th>
              <th>Error</th>
            </tr>
          </thead>
          <tbody>
            {visible.map((job) => (
              <tr key={job.id}>
                <td className="mono">{job.id}</td>
                <td className="op">{job.operation}</td>
                <td className="file" title={job.filename || ""}>{job.filename || "—"}</td>
                <td><StatusBadge status={job.status} /></td>
                <td className="details">{jobDetails(job)}</td>
                <td>{formatClock(job.finished_at)}</td>
                <td className="num">{formatDuration(job.duration_ms)}</td>
                <td className={job.error ? "mono" : "details"}>{job.error || "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {total === 0 && (
          <div className="empty">No tasks recorded yet.</div>
        )}
      </div>
    </section>
  );
}

function SubtitlesPanel({ subtitles, onView, onDelete, deletingId }) {
  return (
    <section className="panel" aria-labelledby="subtitles-title">
      <div className="panel-head">
        <h2 id="subtitles-title">Extracted subtitles</h2>
        <span className="hint">
          Cached SRT files available to view and download · {subtitles.length} stored
        </span>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>File</th>
              <th>Language</th>
              <th className="num">Cues</th>
              <th className="num">Size</th>
              <th>Extracted</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {subtitles.map((item) => (
              <tr key={item.id}>
                <td className="file" title={item.filename}>{item.filename}</td>
                <td>{item.language || "—"}</td>
                <td className="num">{item.cues ?? "—"}</td>
                <td className="num">{formatBytes(item.size_bytes)}</td>
                <td>{item.age_seconds != null ? `${formatAge(item.age_seconds)}` : formatClock(item.updated_at)}</td>
                <td className="actions">
                  <button type="button" className="link-button" onClick={() => onView(item.id)}>
                    View
                  </button>
                  <a className="link-button" href={`/api/subtitles/${item.id}/download`}>
                    Download
                  </a>
                  <button
                    type="button"
                    className="link-button danger-link"
                    onClick={() => onDelete(item)}
                    disabled={deletingId === item.id}
                  >
                    {deletingId === item.id ? "Deleting…" : "Delete"}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {subtitles.length === 0 && (
          <div className="empty">No subtitles have been extracted yet.</div>
        )}
      </div>
    </section>
  );
}

function SubtitleViewer({ entry, error, loading, onClose }) {
  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="viewer-title">
      <div className="modal">
        <header className="modal-head">
          <div>
            <h2 id="viewer-title">{entry ? entry.filename : "Subtitle"}</h2>
            {entry && (
              <p className="hint">
                {entry.language}
                {entry.track_index != null ? ` · track ${entry.track_index}` : ""}
                {" · "}
                <a className="link-button" href={`/api/subtitles/${entry.id}/download`}>
                  Download SRT
                </a>
              </p>
            )}
          </div>
          <button type="button" className="refresh" onClick={onClose}>Close</button>
        </header>
        <div className="modal-body">
          {loading && <div className="empty">Loading subtitle…</div>}
          {error && <div className="offline-banner">{error}</div>}
          {entry && !loading && !error && (
            <pre className="srt-view">{entry.subtitle}</pre>
          )}
        </div>
      </div>
    </div>
  );
}

const TOKEN_STORAGE_KEY = "jacktook-bridge-token";

function storedBridgeToken() {
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

function apiAuthHeaders(extra = {}) {
  const token = storedBridgeToken();
  if (!token) return extra;
  return { ...extra, Authorization: `Bearer ${token}` };
}

function SettingsModal({ onClose, onSaved }) {
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const [message, setMessage] = useState(null);
  const [needsToken, setNeedsToken] = useState(false);
  const [token, setToken] = useState(() => {
    try {
      return window.localStorage.getItem(TOKEN_STORAGE_KEY) || "";
    } catch {
      return "";
    }
  });
  const [form, setForm] = useState(null);
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);

  const authHeaders = useCallback((tokenValue) => {
    const headers = { "Content-Type": "application/json" };
    if (tokenValue && tokenValue.trim()) {
      headers.Authorization = `Bearer ${tokenValue.trim()}`;
    }
    return headers;
  }, []);

  const load = useCallback(async (tokenValue) => {
    setLoading(true);
    setError(null);
    setMessage(null);
    try {
      const response = await fetch("/api/settings", {
        cache: "no-store",
        headers: authHeaders(tokenValue),
      });
      if (response.status === 401 || response.status === 403) {
        setNeedsToken(true);
        setError("A bridge token is required to view and change settings (BRIDGE_TOKEN).");
        setLoading(false);
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      setForm(data.settings);
      setApiKey("");
      setClearKey(false);
      setNeedsToken(false);
      try {
        if (tokenValue && tokenValue.trim()) {
          window.localStorage.setItem(TOKEN_STORAGE_KEY, tokenValue.trim());
        } else {
          window.localStorage.removeItem(TOKEN_STORAGE_KEY);
        }
      } catch {
        /* storage unavailable */
      }
      setLoading(false);
    } catch {
      setError("Could not load settings.");
      setLoading(false);
    }
  }, [authHeaders]);

  useEffect(() => {
    load(token);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const update = (field, value) => {
    setForm((previous) => ({ ...previous, [field]: value }));
  };

  const save = async () => {
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const payload = {
        translation_provider: form.translation_provider,
        deepl_api_url: form.deepl_api_url,
        probe_timeout: Number(form.probe_timeout),
        extract_timeout: Number(form.extract_timeout),
        translate_timeout: Number(form.translate_timeout),
        allow_private_urls: Boolean(form.allow_private_urls),
        cache_ttl_hours: Number(form.cache_ttl_hours),
        max_subtitle_bytes: Number(form.max_subtitle_bytes),
        job_history_limit: Number(form.job_history_limit),
        log_level: form.log_level,
      };
      if (apiKey.trim()) payload.deepl_api_key = apiKey.trim();
      if (clearKey) payload.clear_deepl_api_key = true;
      const response = await fetch("/api/settings", {
        method: "PUT",
        headers: authHeaders(token),
        body: JSON.stringify(payload),
      });
      if (response.status === 401 || response.status === 403) {
        setNeedsToken(true);
        setError("A bridge token is required to save settings (BRIDGE_TOKEN).");
        setSaving(false);
        return;
      }
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.error || `HTTP ${response.status}`);
      }
      const data = await response.json();
      setForm(data.settings);
      setApiKey("");
      setClearKey(false);
      setMessage("Settings saved.");
      setSaving(false);
      onSaved();
    } catch (saveError) {
      setError(`Could not save settings (${saveError.message}).`);
      setSaving(false);
    }
  };

  const reset = async () => {
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const response = await fetch("/api/settings", {
        method: "DELETE",
        headers: authHeaders(token),
      });
      if (response.status === 401 || response.status === 403) {
        setNeedsToken(true);
        setError("A bridge token is required to reset settings (BRIDGE_TOKEN).");
        setSaving(false);
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      setForm(data.settings);
      setApiKey("");
      setClearKey(false);
      setMessage("Settings reset to environment defaults.");
      setSaving(false);
      onSaved();
    } catch (resetError) {
      setError(`Could not reset settings (${resetError.message}).`);
      setSaving(false);
    }
  };

  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="settings-title">
      <div className="modal settings-modal">
        <header className="modal-head">
          <div>
            <h2 id="settings-title">Settings</h2>
            <p className="hint">Runtime overrides saved in /data/settings.json</p>
          </div>
          <button type="button" className="refresh" onClick={onClose}>Close</button>
        </header>
        <div className="modal-body">
          {error && <div className="offline-banner visible" role="alert">{error}</div>}
          {message && <div className="notice">{message}</div>}

          <div className="settings-token-row">
            <label htmlFor="settings-token">Bridge token</label>
            <input
              id="settings-token"
              type="password"
              autoComplete="off"
              placeholder="BRIDGE_TOKEN value (leave empty if unset)"
              value={token}
              onChange={(event) => setToken(event.target.value)}
            />
            <button
              type="button"
              className="refresh"
              onClick={() => load(token)}
              disabled={loading}
            >
              {needsToken ? "Authenticate" : "Reload"}
            </button>
          </div>

          {loading && <div className="empty">Loading settings…</div>}

          {!loading && form && (
            <>
              <div className="settings-grid">
                <div className="field">
                  <label htmlFor="translation_provider">Translation provider</label>
                  <select
                    id="translation_provider"
                    value={form.translation_provider}
                    onChange={(event) => update("translation_provider", event.target.value)}
                  >
                    <option value="deepl">DeepL</option>
                    <option value="disabled">Disabled</option>
                  </select>
                </div>
                <div className="field">
                  <label htmlFor="deepl_api_url">DeepL API URL</label>
                  <input
                    id="deepl_api_url"
                    type="text"
                    value={form.deepl_api_url}
                    onChange={(event) => update("deepl_api_url", event.target.value)}
                  />
                </div>
                <div className="field field-wide">
                  <label htmlFor="deepl_api_key">
                    DeepL API key{" "}
                    <span className={`pill ${form.deepl_api_key_configured ? "ok" : "warn"}`}>
                      {form.deepl_api_key_configured ? "Configured" : "Not configured"}
                    </span>
                  </label>
                  <input
                    id="deepl_api_key"
                    type="password"
                    autoComplete="off"
                    placeholder="Leave blank to keep the current key"
                    value={apiKey}
                    onChange={(event) => setApiKey(event.target.value)}
                  />
                  <label className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={clearKey}
                      onChange={(event) => setClearKey(event.target.checked)}
                    />
                    Remove stored DeepL API key
                  </label>
                </div>

                <div className="field">
                  <label htmlFor="probe_timeout">Probe timeout (s)</label>
                  <input
                    id="probe_timeout"
                    type="number"
                    min="1"
                    max="600"
                    value={form.probe_timeout}
                    onChange={(event) => update("probe_timeout", event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="extract_timeout">Extract timeout (s)</label>
                  <input
                    id="extract_timeout"
                    type="number"
                    min="1"
                    max="900"
                    value={form.extract_timeout}
                    onChange={(event) => update("extract_timeout", event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="translate_timeout">Translate timeout (s)</label>
                  <input
                    id="translate_timeout"
                    type="number"
                    min="1"
                    max="300"
                    value={form.translate_timeout}
                    onChange={(event) => update("translate_timeout", event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="cache_ttl_hours">Cache TTL (hours)</label>
                  <input
                    id="cache_ttl_hours"
                    type="number"
                    min="1"
                    max="8760"
                    value={form.cache_ttl_hours}
                    onChange={(event) => update("cache_ttl_hours", event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="max_subtitle_bytes">Max subtitle bytes</label>
                  <input
                    id="max_subtitle_bytes"
                    type="number"
                    min="1024"
                    step="1024"
                    value={form.max_subtitle_bytes}
                    onChange={(event) => update("max_subtitle_bytes", event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="job_history_limit">Job history limit</label>
                  <input
                    id="job_history_limit"
                    type="number"
                    min="5"
                    max="1000"
                    value={form.job_history_limit}
                    onChange={(event) => update("job_history_limit", event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="log_level">Log level</label>
                  <select
                    id="log_level"
                    value={form.log_level}
                    onChange={(event) => update("log_level", event.target.value)}
                  >
                    {["DEBUG", "INFO", "WARNING", "ERROR"].map((level) => (
                      <option key={level} value={level}>{level}</option>
                    ))}
                  </select>
                </div>
                <div className="field">
                  <label className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={Boolean(form.allow_private_urls)}
                      onChange={(event) => update("allow_private_urls", event.target.checked)}
                    />
                    Allow private / LAN media URLs
                  </label>
                </div>
              </div>

              <div className="modal-actions">
                <button type="button" className="refresh" onClick={reset} disabled={saving}>
                  Reset to defaults
                </button>
                <button type="button" className="primary" onClick={save} disabled={saving}>
                  {saving ? "Saving…" : "Save settings"}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

export default function App() {
  const { data, error, updatedAt, loading, refresh } = useStatus();
  const now = useNow();
  const service = data?.service || {};
  const jobs = data?.jobs || { active: [], recent: [], counters: {} };
  const cache = data?.cache || {};
  const subtitles = data?.subtitles || [];
  const [viewer, setViewer] = useState({ open: false, loading: false, error: null, entry: null });
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [clearingJobs, setClearingJobs] = useState(false);
  const [deletingId, setDeletingId] = useState(null);
  const [actionFeed, setActionFeed] = useState(null);

  useEffect(() => {
    if (!actionFeed) return undefined;
    const timer = window.setTimeout(() => setActionFeed(null), 5000);
    return () => window.clearTimeout(timer);
  }, [actionFeed]);

  const isAuthError = (response) => response.status === 401 || response.status === 403;

  const clearRecentJobs = useCallback(async () => {
    if (!window.confirm("Clear all recent tasks? This removes the task history.")) return;
    setClearingJobs(true);
    try {
      const response = await fetch("/api/jobs", {
        method: "DELETE",
        headers: apiAuthHeaders(),
      });
      if (isAuthError(response)) {
        setActionFeed({
          tone: "error",
          text: "Bridge token required to clear tasks. Set it in Settings.",
        });
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setActionFeed({ tone: "ok", text: "Recent tasks cleared." });
      await refresh();
    } catch {
      setActionFeed({ tone: "error", text: "Could not clear recent tasks." });
    } finally {
      setClearingJobs(false);
    }
  }, [refresh]);

  const deleteSubtitle = useCallback(async (item) => {
    if (!window.confirm(`Delete "${item.filename}" from the subtitle cache?`)) return;
    setDeletingId(item.id);
    try {
      const response = await fetch(`/api/subtitles/${item.id}`, {
        method: "DELETE",
        headers: apiAuthHeaders(),
      });
      if (isAuthError(response)) {
        setActionFeed({
          tone: "error",
          text: "Bridge token required to delete subtitles. Set it in Settings.",
        });
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setActionFeed({ tone: "ok", text: `Deleted ${item.filename}.` });
      await refresh();
    } catch {
      setActionFeed({ tone: "error", text: "Could not delete the subtitle." });
    } finally {
      setDeletingId(null);
    }
  }, [refresh]);

  const openSubtitle = useCallback(async (cacheId) => {
    setViewer({ open: true, loading: true, error: null, entry: null });
    try {
      const response = await fetch(`/api/subtitles/${cacheId}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const entry = await response.json();
      setViewer({ open: true, loading: false, error: null, entry });
    } catch {
      setViewer({
        open: true,
        loading: false,
        error: "Could not load the subtitle. It may have expired from the cache.",
        entry: null,
      });
    }
  }, []);

  const closeViewer = useCallback(() => {
    setViewer({ open: false, loading: false, error: null, entry: null });
  }, []);

  useEffect(() => {
    if (!viewer.open) return undefined;
    const onKey = (event) => {
      if (event.key === "Escape") closeViewer();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [viewer.open, closeViewer]);

  const connectionTone = error ? "bad" : data ? "ok" : "";
  const connectionText = error ? "Offline" : data ? "Online" : "Connecting…";

  return (
    <div className="page">
      <header>
        <div className="brand">
          <div className="mark" aria-hidden="true">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <rect x="3" y="4" width="18" height="14" rx="2" />
              <path d="M7 14h4M7 10h10" />
              <path d="M3 21h18" />
            </svg>
          </div>
          <div>
            <h1>Jacktook Subtitle Bridge</h1>
            <p>Operation status dashboard · auto-refresh every 2 s</p>
          </div>
        </div>
        <div className="header-actions">
          <DotPill tone={connectionTone}>{connectionText}</DotPill>
          <span className="pill">Last update: {updatedAt ? formatClock(updatedAt) : "—"}</span>
          <button className="refresh" type="button" onClick={refresh} disabled={loading}>
            Refresh now
          </button>
          <button className="refresh" type="button" onClick={() => setSettingsOpen(true)}>
            Settings
          </button>
        </div>
      </header>

      {error && (
        <div className="offline-banner" role="alert">
          Cannot reach the subtitle bridge service. Retrying automatically…
        </div>
      )}

      {actionFeed && (
        <div
          className={actionFeed.tone === "error" ? "offline-banner visible" : "notice"}
          role="status"
        >
          {actionFeed.text}
        </div>
      )}

      <div className="cards">
        <ServiceCard service={service} />
        <TasksCard service={service} jobs={jobs} />
        <CacheCard cache={cache} />
      </div>

      <SubtitlesPanel
        subtitles={subtitles}
        onView={openSubtitle}
        onDelete={deleteSubtitle}
        deletingId={deletingId}
      />
      <ActiveTable active={jobs.active || []} now={now} />
      <RecentTable
        recent={jobs.recent || []}
        onClear={clearRecentJobs}
        clearing={clearingJobs}
      />

      <p className="foot">
        Read-only status view. Media URLs and bearer tokens are never recorded or shown;
        only the file basename is shown.
      </p>

      {viewer.open && (
        <SubtitleViewer
          entry={viewer.entry}
          error={viewer.error}
          loading={viewer.loading}
          onClose={closeViewer}
        />
      )}
      {settingsOpen && (
        <SettingsModal
          onClose={() => setSettingsOpen(false)}
          onSaved={refresh}
        />
      )}
    </div>
  );
}
