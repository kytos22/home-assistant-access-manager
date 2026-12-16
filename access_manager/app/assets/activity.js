/* Activity filters and downloaded records only live in this panel session. */
window.createActivityLog = function ({
  request, mutate, t, esc, normalize, openConfirm, closeConfirm, showError, enhanceResponsiveTables,
}) {
  const field = name => document.getElementById("log-" + name);
  const body = document.getElementById("events-body");
  const filters = ["search", "event-filter", "door", "from", "to"];
  const daysLabel = days => days === 1 ? t("one_day") : t("days", {count: days});
  let state, language, active = false;
  let controller, timer, lastQuery, result, summaryKey;
  let page = 1, snapshot, downloading = false;

  function options(select, choices) {
    const value = select.value;
    const html = choices.map(([id, label]) => `<option value="${esc(id)}">${esc(label)}</option>`).join("");
    if (select.innerHTML === html) return;
    select.innerHTML = html;
    if (choices.some(([id]) => String(id) === value)) select.value = value;
  }

  function controls() {
    if (!active) return;
    field("previous").disabled = !result || result.page <= 1;
    field("next").disabled = !result || result.page * result.page_size >= result.total;
    field("export").disabled = !result?.total || downloading;
    field("latest").hidden = !result || result.snapshot >= state.activity.latest;
    field("clear").hidden = !filters.some(name => field(name).value);
    field("page-size").parentElement.hidden = !result || result.total <= 10;
    const count = filters.slice(1).filter(name => field(name).value).length;
    field("filters").textContent = t("log_filters") + (count ? " (" + count + ")" : "");
  }

  function transitionState(value, eventType) {
    if (eventType.startsWith("door_physically_")) {
      if (value === "on") return t("state_open");
      if (value === "off") return t("state_closed");
    }
    return ["locked", "unlocked", "open", "closed", "locking", "unlocking", "opening", "jammed"].includes(value) ? t("state_" + value) : value || "?";
  }

  function row(event) {
    const parts = [];
    const type = event.event_type;
    const tone = type.endsWith("_denied") ? " denied" : type.endsWith("_granted") ? " granted" : "";
    if (["fingerprint", "keypad", "shared_keypad", "mobile_nfc"].includes(event.credential_type)) {
      parts.push(`<span class="log-source log-method">${esc(t("method_" + event.credential_type))}</span>`);
    }
    if (event.detail && !(event.previous_state || event.new_state)) parts.push(`<span>${esc(event.detail)}</span>`);
    if (event.door_id) parts.push(`<span>${esc(t("door"))}: ${esc(event.door_name || event.door_id)}</span>`);
    if (event.entity_id) parts.push(`<span>${esc(event.entity_id)}</span>`);
    if (event.previous_state || event.new_state) {
      const before = transitionState(event.previous_state, type), after = transitionState(event.new_state, type);
      parts.push(`<span>${esc(t("transition"))}: ${esc(before)} → ${esc(after)}</span>`);
    }
    if (event.source) {
      const source = event.source === "firmware_update" ? "source_firmware" :
        event.source === "home_assistant_mobile_app" ? "source_mobile" :
        event.source === "access_manager" ? "source_access_manager" : "source_external";
      parts.push(`<span class="log-source">${esc(t(source))}</span>`);
    }
    const metric = value => `<td class="event-metric${value == null ? " absent" : ""}">${esc(value ?? "—")}</td>`;
    return `<tr><td class="muted">${esc(new Date(event.occurred_at).toLocaleString(language))}</td>
      <td class="event-type${tone}">${esc(t(type))}</td>${metric(event.slot)}${metric(event.confidence)}
      <td><div class="log-detail">${parts.join("")}</div></td></tr>`;
  }

  // Local calendar boundaries can be 23 or 25 hours apart on clock-change days.
  function boundary(date, nextDay = false) {
    const instant = new Date(date + "T00:00:00");
    if (nextDay) instant.setDate(instant.getDate() + 1);
    return instant.toISOString().replace(".000Z", "+00:00");
  }

  function params() {
    const query = field("search").value.trim();
    const start = field("from").value, end = field("to").value;
    if (filters.some(name => !field(name).validity.valid) || (start && end && start > end)) return null;
    return {
      page, page_size: Number(field("page-size").value), snapshot, query,
      event_type: field("event-filter").value, door_id: field("door").value,
      start: start ? boundary(start) : "", end: end ? boundary(end, true) : "",
      translated_types: query ? state.activity.types.filter(type => normalize(t(type)).includes(normalize(query))) : [],
    };
  }

  function cancel() {
    clearTimeout(timer);
    controller?.abort();
    controller = null;
  }

  function load(delay = 0) {
    cancel();
    result = null;
    controls();
    body.replaceChildren();
    field("retry").hidden = true;
    if (!active) return;
    const query = params();
    if (!query) {
      field("results").textContent = t("log_invalid_range");
      return;
    }
    field("results").textContent = t("loading");
    controller = new AbortController();
    const {signal} = controller;
    timer = setTimeout(async () => {
      try {
        const response = await request("activity/search", {method:"POST", body:JSON.stringify(query), signal});
        if (signal.aborted) return;
        if (!Array.isArray(response.events) || !Number.isInteger(response.total) ||
            !Number.isInteger(response.snapshot) || !Number.isInteger(response.page) ||
            response.page_size !== query.page_size) throw new Error(t("invalid_response"));
        const offset = (response.page - 1) * response.page_size;
        const empty = filters.some(name => field(name).value) ? "log_empty" : "no_records";
        body.innerHTML = response.events.length ? response.events.map(row).join("") :
          `<tr><td colspan="5" class="empty">${esc(t(empty))}</td></tr>`;
        enhanceResponsiveTables();
        page = response.page;
        result = response;
        lastQuery = {...query, snapshot: response.snapshot};
        field("results").textContent = response.total === 1 ? t("activity_single") : t("activity_results", {
          start: response.total ? offset + 1 : 0, end: offset + response.events.length, total:response.total,
        });
      } catch {
        if (signal.aborted) return;
        field("results").textContent = t("log_failed");
        field("retry").hidden = false;
      } finally {
        if (!signal.aborted) {
          controller = null;
          controls();
        }
      }
    }, delay);
  }

  function reset(delay = 0) {
    page = 1;
    snapshot = undefined;
    load(delay);
  }

  function move(delta) {
    if (!result) return;
    page = result.page + delta;
    snapshot = result.snapshot;
    load();
  }

  function sync(data, locale, visible) {
    state = data;
    language = locale;
    if (!visible || !data.activity) {
      if (active) {
        cancel();
        body.replaceChildren();
        result = lastQuery = null;
      }
      active = false;
      field("export").disabled = true;
      field("results").textContent = visible ? t("log_failed") : "";
      return;
    }
    const {types, first, latest} = data.activity;
    const doors = data.doors.map(door => [door.id, door.name]);
    const key = JSON.stringify([locale, first, data.log_retention_days, doors]);
    const before = [field("event-filter").value, field("door").value];
    options(field("event-filter"), [["", t("all_events")], ...types.map(type => [type, t(type)])]);
    options(field("door"), [["", t("all_doors")], ...doors]);
    options(field("retention"), data.log_retention_options.map(days => [days, daysLabel(days)]));
    field("retention").value = String(data.log_retention_days);
    field("page-size").setAttribute("aria-label", t("log_page_size"));
    const filtersChanged = field("event-filter").value !== before[0] || field("door").value !== before[1];
    const changed = !active || key !== summaryKey;
    active = true;
    summaryKey = key;
    if (filtersChanged || (snapshot !== undefined && snapshot > latest)) reset();
    else if (changed || (result && snapshot === undefined && latest > result.snapshot)) load();
    else controls();
  }

  field("search").addEventListener("input", () => reset(240));
  field("filters").addEventListener("click", event => {
    const button = event.currentTarget;
    button.setAttribute("aria-expanded", String(button.getAttribute("aria-expanded") !== "true"));
  });
  for (const name of [...filters.slice(1), "page-size"]) {
    field(name).addEventListener("change", () => reset());
  }
  field("clear").addEventListener("click", () => {
    filters.forEach(name => field(name).value = "");
    reset();
    field("search").focus();
  });
  field("latest").addEventListener("click", () => reset());
  field("retry").addEventListener("click", () => load());
  field("previous").addEventListener("click", () => move(-1));
  field("next").addEventListener("click", () => move(1));

  field("retention").addEventListener("change", () => {
    const days = Number(field("retention").value), before = state.log_retention_days;
    field("retention").value = String(before);
    if (!active || days === before) return;
    const save = () => mutate("settings/log-retention", "PUT", {
      days, expected_days:before, acknowledge:days < before,
    });
    if (days > before) return void save();
    openConfirm({
      title:t("retention_title"), confirmLabel:t("retention_action"),
      message:t("retention_warning", {before:daysLabel(before), after:daysLabel(days)}),
      onConfirm: async () => { closeConfirm(); await save(); },
    });
  });

  field("export").addEventListener("click", () => {
    if (!result?.total || downloading) return;
    const query = lastQuery;
    openConfirm({
      title:t("export_activity"), confirmLabel:t("export_csv"), danger:false,
      message:t("export_warning", {events:result.total === 1 ? t("activity_single") : t("activity_count", {count:result.total})}),
      onConfirm: async () => {
        closeConfirm();
        downloading = true;
        controls();
        try {
          const blob = await request("activity/export", {method:"POST", body:JSON.stringify(query)});
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = `access-manager-${new Date().toISOString().slice(0, 10)}.csv`;
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) {
          showError(error.message);
        } finally {
          downloading = false;
          controls();
        }
      },
    });
  });

  return {sync};
};
