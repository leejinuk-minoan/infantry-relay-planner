"use strict";

(function installApp() {
  const STORAGE_KEY = "relay-planner-autosave-v2";
  // Equipment reserve fitted to the 1st field test (2026-11-24, 80 links).
  // Projects saved before this calibration carry no basis tag and are moved
  // to the calibrated default on load.
  const DEFAULT_SYSTEM_MARGIN_DB = 17.0;
  const MARGIN_BASIS = "field-1st-2026-11-24-demshift-bilinear";
  const state = {
    command: null,
    commandAntenna: "long",
    units: [{id: "U1", name: "1부대", route: []}],
    activeUnitId: "U1",
    relayAntennas: ["long", "long", "long"],
    systemMarginDb: DEFAULT_SYSTEM_MARGIN_DB,
    result: null,
    selectedPlanId: null,
    mode: "none",
    editPoint: null,
  };
  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));
  let cursorTimer = null;
  let cursorRequest = 0;
  let relayDragBusy = false;
  const activeUnit = () => state.units.find((unit) => unit.id === state.activeUnitId) || state.units[0];
  const activeRoute = () => activeUnit().route;

  async function api(path, body) {
    const options = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
    const response = await fetch(path, options);
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "요청에 실패했습니다.");
    return payload;
  }

  function toast(message, error = false, durationMs = 3200) {
    const element = $("#toast");
    element.textContent = message;
    element.style.background = error ? "#9e3333" : "#182b37";
    element.classList.remove("hidden");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => element.classList.add("hidden"), durationMs);
  }

  function setMode(mode) {
    state.mode = mode;
    window.RelayMap.setMode(mode);
    $("#mode-command").classList.toggle("active", mode === "command");
    $("#mode-route").classList.toggle("active", mode === "route");
    $("#map-hint").textContent = mode === "command"
      ? "지도에서 지휘소 위치를 클릭하십시오."
      : mode === "route"
        ? `${activeUnit().name} 기동로 점을 순서대로 클릭하십시오. (${activeRoute().length}/30)`
        : "표식을 드래그하면 위치를 수정할 수 있습니다.";
  }

  async function samplePoint(lngLat) {
    return api("/api/sample", {lon: Number(lngLat.lng ?? lngLat.lon), lat: Number(lngLat.lat)});
  }

  async function setCommandFromMap(lngLat, dragged = false) {
    const previous = state.command;
    try {
      state.command = await samplePoint(lngLat);
      $("#command-mgrs").value = state.command.mgrs;
      setMode("none");
      invalidateResult();
      refresh();
      toast(dragged ? "지휘소 위치를 수정했습니다." : "지휘소 위치를 지정했습니다.");
    } catch (error) {
      state.command = previous;
      refresh();
      toast(error.message, true);
    }
  }

  async function addRoutePoint(lngLat) {
    if (activeRoute().length >= 30) return toast("부대별 기동로 점은 최대 30개입니다.", true);
    try {
      const point = await samplePoint(lngLat);
      activeRoute().push(point);
      invalidateResult();
      refresh();
      if (activeRoute().length === 30) setMode("none");
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function dragRoutePoint(unitId, index, lngLat) {
    const unit = state.units.find((item) => item.id === unitId);
    if (!unit) return;
    const previous = unit.route[index];
    try {
      unit.route[index] = await samplePoint(lngLat);
      invalidateResult();
      refresh();
    } catch (error) {
      unit.route[index] = previous;
      refresh();
      toast(error.message, true);
    }
  }

  function invalidateResult() {
    state.result = null;
    state.selectedPlanId = null;
    window.RelayMap.clearResults();
    $("#result-empty").classList.remove("hidden");
    $("#result-content").classList.add("hidden");
    $("#relocation-content").className = "empty-state";
    $("#relocation-content").textContent = "입력 변경으로 이전 결과가 만료되었습니다.";
    $("#analysis-status").textContent = "재분석 필요";
    saveAutosave();
    renderSettings();
  }

  function switchTab(name) {
    $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
    $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.dataset.panel === name));
  }

  function routeDistanceM(route = activeRoute()) {
    let distance = 0;
    for (let index = 1; index < route.length; index++) {
      const a = route[index - 1];
      const b = route[index];
      const lat1 = a.lat * Math.PI / 180;
      const lat2 = b.lat * Math.PI / 180;
      const dLat = lat2 - lat1;
      const dLon = (b.lon - a.lon) * Math.PI / 180;
      const value = Math.sin(dLat / 2) ** 2 + Math.cos(lat1) * Math.cos(lat2) * Math.sin(dLon / 2) ** 2;
      distance += 6371000 * 2 * Math.atan2(Math.sqrt(value), Math.sqrt(1 - value));
    }
    return distance;
  }

  function formatElapsed(seconds) {
    const rounded = Math.max(0, Math.round(seconds));
    const hours = Math.floor(rounded / 3600);
    const minutes = Math.floor((rounded % 3600) / 60);
    return `T+${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`;
  }

  function roadText(road) {
    if (!road) return "도로정보 없음";
    if (road.edge_distance_m === null) return road.class_name;
    const tier = road.tier_m ? `${road.tier_m} m 이내` : "30 m 초과";
    return `도로 가장자리 ${road.edge_distance_m} m (${tier}) · ${road.class_name}/${road.kind_name}`;
  }

  function roadsideCount(plan) {
    return plan.relays.filter((relay) => relay.road && relay.road.tier_m).length;
  }

  function refresh() {
    const unit = activeUnit();
    const route = unit.route;
    window.RelayMap.renderInputs(state.command, state.units, state.activeUnitId);
    $("#command-card").classList.toggle("empty", !state.command);
    $("#command-card").innerHTML = state.command
      ? `<strong>${state.command.mgrs}</strong><br>DEM ${state.command.dem_msl_m.toFixed(1)} m · DSM ${state.command.dsm_msl_m.toFixed(1)} m<br>안테나 중심고도 DEM +5 m`
      : "지휘소를 지정하십시오.";
    $("#route-count").textContent = `${route.length} / 30`;
    $("#footer-route").textContent = `기동부대 ${state.units.length}개 · 총 ${state.units.reduce((sum, item) => sum + item.route.length, 0)}점`;
    const distance = routeDistanceM(route);
    $("#route-summary").classList.toggle("empty", route.length < 2);
    $("#route-summary").innerHTML = route.length < 2
      ? "최소 2개 점이 필요합니다."
      : `${unit.name} 도상거리 <strong>${(distance / 1000).toFixed(2)} km</strong><br>4 km/h 기준 예상시간 <strong>${formatElapsed(distance / (4000 / 3600))}</strong>`;
    renderRouteList(unit);
    $("#unit-list").innerHTML = state.units.map((item, index) => `
      <button class="unit-chip ${item.id === state.activeUnitId ? "active" : ""}" data-unit-id="${item.id}">
        <i style="background:${["#1f6feb", "#8b5cf6", "#e07a1f", "#d13f73", "#15935f"][index]}"></i>
        ${item.name} <small>${item.route.length}점</small>
      </button>`).join("");
    $("#add-unit").disabled = state.units.length >= 5;
    $("#remove-unit").disabled = state.units.length <= 1;
    $("#footer-relays").textContent = `중계소 ${state.relayAntennas.length}개`;
    if (state.mode === "route") {
      $("#map-hint").textContent = `${unit.name} 기동로 점을 순서대로 클릭하십시오. (${route.length}/30)`;
    } else if (state.mode === "none") {
      $("#map-hint").textContent = !state.command
        ? "지휘소 지정부터 시작하십시오."
        : route.length < 2
          ? `${unit.name} 기동로 점을 2개 이상 입력하십시오.`
          : "표식을 드래그하면 위치를 수정할 수 있습니다.";
    }
    renderRelayInputs();
    saveAutosave();
  }

  const pointLabel = (index) => `P${String(index + 1).padStart(2, "0")}`;
  const escapeHtml = (text) => String(text).replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch]));

  function renderRouteList(unit) {
    const edit = state.editPoint && state.editPoint.unitId === unit.id && state.editPoint.index < unit.route.length ? state.editPoint : null;
    $("#route-list").innerHTML = unit.route.map((point, index) => {
      if (edit && edit.index === index) {
        return `<li class="editing">
          <span class="point-id">${pointLabel(index)}</span>
          <form class="point-edit" data-edit-form="${index}">
            <input id="point-edit-input" value="${escapeHtml(edit.draft)}" aria-label="${pointLabel(index)} MGRS 좌표" autocomplete="off" spellcheck="false">
            <button type="submit" class="primary">적용</button>
            <button type="button" class="secondary" data-cancel-edit>취소</button>
          </form>
          <small class="point-edit-note${edit.error ? " error" : ""}">${edit.error ? escapeHtml(edit.error) : `현재 ${point.mgrs} · Enter 적용 · Esc 취소`}</small>
        </li>`;
      }
      return `<li data-edit-point="${index}" title="클릭: 좌표 수정"><span class="point-id">${pointLabel(index)}</span><span>${point.mgrs}</span><button data-delete-point="${index}" title="삭제">×</button></li>`;
    }).join("");
    if (edit) {
      const input = $("#point-edit-input");
      if (input && document.activeElement !== input) {
        input.focus();
        if (!edit.selected) { input.select(); edit.selected = true; } else input.setSelectionRange(input.value.length, input.value.length);
      }
    }
  }

  function startPointEdit(index) {
    const point = activeRoute()[index];
    if (!point) return;
    state.editPoint = {unitId: state.activeUnitId, index, draft: point.mgrs, error: ""};
    refresh();
  }

  function cancelPointEdit() {
    if (!state.editPoint) return;
    state.editPoint = null;
    refresh();
  }

  // Full MGRS, or the 100 km square + digits ("DG 30123 95051"), or digits
  // only ("30123 95051") — the missing prefix comes from the current point.
  function completeMgrs(text, current) {
    const value = String(text).toUpperCase().replace(/\s+/g, "");
    const prefix = String(current || "").toUpperCase().match(/^(\d{1,2}[C-HJ-NP-X])([A-HJ-NP-Z]{2})/);
    if (prefix && /^\d+$/.test(value)) return prefix[1] + prefix[2] + value;
    if (prefix && /^[A-HJ-NP-Z]{2}\d+$/.test(value)) return prefix[1] + value;
    return value;
  }

  async function submitPointEdit(index) {
    const edit = state.editPoint;
    const unit = state.units.find((item) => item.id === edit?.unitId);
    if (!edit || !unit || !unit.route[index]) return cancelPointEdit();
    const input = $("#point-edit-input");
    edit.draft = input ? input.value : edit.draft;
    const previous = unit.route[index];
    try {
      const target = await api("/api/mgrs", {mgrs: completeMgrs(edit.draft, previous.mgrs)});
      const point = await samplePoint({lng: target.lon, lat: target.lat});
      unit.route[index] = point;
      state.editPoint = null;
      invalidateResult();
      refresh();
      window.RelayMap.zoomTo([point.lon, point.lat]);
      toast(`${unit.name} ${pointLabel(index)} 좌표를 ${point.mgrs}(으)로 수정했습니다.`);
    } catch (error) {
      unit.route[index] = previous;
      if (state.editPoint === edit) {
        edit.error = error.message;
        refresh();
      } else toast(error.message, true);
    }
  }

  function renderRelayInputs() {
    $("#relay-count").value = String(state.relayAntennas.length);
    $("#relay-count-output").textContent = `${state.relayAntennas.length}개`;
    $("#relay-list").innerHTML = state.relayAntennas.map((antenna, index) => `
      <div class="relay-row"><strong>R${String(index + 1).padStart(2, "0")}</strong>
      <select data-relay-index="${index}">
        <option value="long" ${antenna === "long" ? "selected" : ""}>롱 안테나 · 8 km</option>
        <option value="short" ${antenna === "short" ? "selected" : ""}>숏 안테나 · 4 km</option>
      </select></div>`).join("");
  }

  function selectedPlan() {
    return state.result && state.result.plans.find((plan) => plan.id === state.selectedPlanId);
  }

  function renderResults() {
    const result = state.result;
    if (!result) return;
    const plan = selectedPlan() || result.plans[0];
    const phases = plan.phase_connectivity || {};
    const phasePercent = (phase) => phases[phase]?.connected_percent ?? "-";
    state.selectedPlanId = plan.id;
    $("#result-empty").classList.add("hidden");
    $("#result-content").classList.remove("hidden");
    $("#plan-cards").innerHTML = result.plans.map((item) => `
      <button class="plan-card ${item.id === plan.id ? "active" : ""}" data-plan-id="${item.id}">
        <header><strong>${item.name}</strong><span class="badge ${item.success ? "success" : "fail"}">${item.success ? "성공" : "실패"}</span></header>
        <small>연결 ${item.connected_percent}% · 중/후반 ${item.mid_rear_connected_percent ?? "-"}% · 최장 음영 ${(item.longest_gap_m / 1000).toFixed(2)} km · 중계소 ${item.relays.length}개${item.id === "road" ? ` · 도로 30 m 이내 ${roadsideCount(item)}/${item.relays.length}` : ""}</small>
      </button>`).join("");
    $("#result-metrics").innerHTML = [
      ["연결 분석점", `${plan.connected_points} / ${plan.analysis_points}`],
      ["연결률", `${plan.connected_percent}%`],
      ["전반 연결률", `${phasePercent("front")}%`],
      ["중반 연결률", `${phasePercent("middle")}%`],
      ["후반 연결률", `${phasePercent("rear")}%`],
      ["전체 음영거리", `${(plan.total_gap_m / 1000).toFixed(2)} km`],
      ["최악 링크 여유", plan.worst_margin_db === null ? "-" : `${plan.worst_margin_db} dB`],
    ].map(([label, value]) => `<div class="metric"><span>${label}</span><strong>${value}</strong></div>`).join("");
    $("#unit-results").innerHTML = plan.units.map((unit) => `
      <div class="unit-result"><i style="background:${unit.color}"></i><strong>${unit.name}</strong>
      <span class="badge ${unit.success ? "success" : "fail"}">${unit.connected_percent}%</span>
      <small>${unit.connected_points}/${unit.analysis_points}점 · 전/중/후 ${unit.phases?.front?.connected_percent ?? "-"}/${unit.phases?.middle?.connected_percent ?? "-"}/${unit.phases?.rear?.connected_percent ?? "-"}% · 음영 ${(unit.total_gap_m / 1000).toFixed(2)} km</small></div>`).join("");
    $("#result-relays").innerHTML = plan.relays.length ? plan.relays.map((relay) => `
      <div class="result-item ${relay.network_connected === false ? "danger" : ""}" data-relay-id="${relay.id}"><strong>${relay.id} · ${relay.antenna === "long" ? "롱" : "숏"} 안테나${relay.extended_los ? " · 장거리 LOS" : ""}</strong><br>${relay.mgrs}<br>${relay.network_connected === false ? "지휘소 연결경로 없음" : `${relay.parent_id} 연결 · 여유 ${relay.parent_margin_db} dB · 회절 ${relay.parent_diffraction_db} dB`}<br>${roadText(relay.road)}<br><small>지도에서 드래그 또는 우클릭 → 중계소 위치이동 · 클릭: 중계범위 격자</small></div>`).join("") : "<div class='empty-state'>연결 가능한 중계소 배치를 찾지 못했습니다.</div>";
    $("#gap-list").innerHTML = plan.gaps.length ? plan.gaps.map((gap) => `
      <div class="result-item danger" data-gap-id="${gap.id}"><strong>${gap.id} · ${gap.unit_name} 기동로 수정 검토</strong><br>${gap.start_mgrs} → ${gap.end_mgrs}<br>${(gap.distance_m / 1000).toFixed(2)} km · ${formatElapsed(gap.entry_elapsed_s)}~${formatElapsed(gap.exit_elapsed_s)} · 음영 ${Math.round(gap.duration_s / 60)}분<br>${gap.cause}</div>`).join("") : "<div class='info-card'>예상 음영구간이 없습니다.</div>";
    window.RelayMap.showPlan(plan, state.command, result.relocation);
    renderRelocation();
    $("#analysis-status").textContent = plan.success ? `성공 ${plan.connected_percent}%` : `실패 ${plan.connected_percent}%`;
    $("#analysis-status").className = `status-chip ${plan.success ? "ready" : "error"}`;
  }

  function renderRelocation() {
    const result = state.result;
    const target = $("#relocation-content");
    if (!result.relocation_required) {
      target.className = "info-card";
      target.innerHTML = "고정배치가 80% 성공 기준을 달성했습니다.<br>미연결 구간은 추천결과에서 계속 확인할 수 있습니다.";
      return;
    }
    if (!result.relocation.length) {
      target.className = "empty-state";
      target.textContent = "즉시 이동 후보를 찾지 못했습니다. 중계소 수 또는 기동로 수정이 필요합니다.";
      return;
    }
    target.className = "result-list";
    target.innerHTML = result.relocation.map((item) => `
      <div class="result-item warning" data-relocation-phase="${item.phase}"><strong>${item.phase}단계 · ${item.unit_name} 지원 · ${item.relay_id} 즉시 이동</strong><br>전환점 ${item.trigger_mgrs}<br>${item.from_mgrs} → ${item.to_mgrs}<br>도상 이동거리 ${(item.movement_distance_m / 1000).toFixed(2)} km · 해당 부대 이후 기동구간 연결률 ${item.expected_future_connected_percent_before}% → ${item.expected_future_connected_percent_after}%<br>${item.parent_id} 연결여유 ${item.parent_margin_db} dB 검증</div>`).join("");
  }

  async function runAnalysis() {
    if (!state.command) return toast("지휘소를 먼저 지정하십시오.", true);
    const incomplete = state.units.find((unit) => unit.route.length < 2);
    if (incomplete) return toast(`${incomplete.name} 기동로 점을 최소 2개 입력하십시오.`, true);
    $("#analysis-progress").classList.remove("hidden");
    $("#run-analysis").disabled = true;
    $("#analysis-status").textContent = "분석 중";
    $("#analysis-status").className = "status-chip pending";
    setMode("none");
    try {
      state.result = await api("/api/analyze", {
        command: {lon: state.command.lon, lat: state.command.lat},
        command_antenna: state.commandAntenna,
        units: state.units.map((unit) => ({id: unit.id, name: unit.name, route: unit.route.map(({lon, lat}) => ({lon, lat}))})),
        relay_antennas: state.relayAntennas,
        system_margin_db: state.systemMarginDb,
      });
      state.result.system_margin_db = state.systemMarginDb;
      state.selectedPlanId = state.result.best_plan_id;
      renderSettings();
      renderResults();
      toast("고정배치와 이동배치 분석을 완료했습니다.");
    } catch (error) {
      $("#analysis-status").textContent = "분석 오류";
      $("#analysis-status").className = "status-chip error";
      toast(error.message, true);
    } finally {
      $("#analysis-progress").classList.add("hidden");
      $("#run-analysis").disabled = false;
    }
  }

  async function showRelayCoverage(relay) {
    const popup = $("#map-popup");
    popup.classList.remove("hidden");
    popup.innerHTML = `<strong>${relay.id} 통신망 분석 중</strong><br>보병 단말 DEM +2 m 기준`;
    try {
      const coverage = await api("/api/coverage", {relay: {lon: relay.lon, lat: relay.lat}, antenna: relay.antenna, system_margin_db: state.systemMarginDb});
      window.RelayMap.showCoverage(coverage.geojson, coverage.extended_geojson);
      popup.innerHTML = `<button class="map-info-close" title="닫기">×</button><strong>${relay.id} 통신망 · ${relay.antenna === "long" ? "롱" : "숏"} 안테나</strong><br>
        <span>격자 ${coverage.grid_spacing_m} m · 보병 DEM +2 m · 장비 여유 ${signedDb(coverage.system_margin_db || 0)} · 명목거리 ${coverage.relay.range_m / 1000} km 내 연결 ${coverage.connected_percent}%</span>
        <div class="coverage-legend"><i class="very-good"></i>초록 ≥6 dB <i class="good"></i>황색 3~&lt;6 dB <i class="caution"></i>주황 &gt;0~&lt;3 dB <i class="bad"></i>적색 ≤0 dB</div>
        <small>격자는 보병 수신범위입니다. 지휘소↔중계소는 두 안테나 사이 링크여유를 별도 판정합니다.</small>`;
      popup.querySelector("button").addEventListener("click", () => { popup.classList.add("hidden"); window.RelayMap.clearCoverage(); });
      toast(`${relay.id} 통신범위 격자를 표시했습니다.`);
    } catch (error) {
      popup.classList.add("hidden");
      toast(error.message, true);
    }
  }

  async function moveRelayAndReanalyze(relay, lngLat) {
    if (relayDragBusy) {
      toast("이전 중계소 위치를 재분석하고 있습니다.", true);
      renderResults();
      return;
    }
    const plan = selectedPlan();
    if (!plan) return;
    relayDragBusy = true;
    $("#analysis-status").textContent = `${relay.id} 재분석 중`;
    $("#analysis-status").className = "status-chip pending";
    const relays = plan.relays.map((item) => ({
      id: item.id,
      antenna: item.antenna,
      lon: item.id === relay.id ? Number(lngLat.lng) : item.lon,
      lat: item.id === relay.id ? Number(lngLat.lat) : item.lat,
    }));
    try {
      const response = await api("/api/reanalyze-relays", {
        command: {lon: state.command.lon, lat: state.command.lat},
        command_antenna: state.commandAntenna,
        units: state.units.map((unit) => ({id: unit.id, name: unit.name, route: unit.route.map(({lon, lat}) => ({lon, lat}))})),
        relays,
        plan_id: plan.id,
        plan_name: plan.name.includes("사용자 조정") ? plan.name : `${plan.name} · 사용자 조정`,
        system_margin_db: state.systemMarginDb,
      });
      const index = state.result.plans.findIndex((item) => item.id === plan.id);
      state.result.plans[index] = response.plan;
      state.result.relocation = [];
      state.result.relocation_required = !response.plan.success;
      renderResults();
      toast(`${relay.id} 이동 위치를 기준으로 기동로 연결을 다시 분석했습니다.`);
    } catch (error) {
      renderResults();
      toast(error.message, true);
    } finally {
      relayDragBusy = false;
    }
  }

  function updateCursorMgrs(lngLat) {
    clearTimeout(cursorTimer);
    const requestId = ++cursorRequest;
    cursorTimer = setTimeout(async () => {
      try {
        const value = await api("/api/to-mgrs", {lon: lngLat.lng, lat: lngLat.lat});
        if (requestId === cursorRequest) $("#cursor-mgrs").textContent = `MGRS ${value.mgrs}`;
      } catch (_) {
        if (requestId === cursorRequest) $("#cursor-mgrs").textContent = "MGRS -";
      }
    }, 100);
  }

  async function showCoverageCell(properties, lngLat) {
    const popup = $("#map-popup");
    let mgrs = "-";
    try { mgrs = (await api("/api/to-mgrs", {lon: lngLat.lng, lat: lngLat.lat})).mgrs; } catch (_) { /* keep */ }
    const number = (value) => value === null || value === undefined || value === "" ? "-" : `${Number(value).toFixed(2)} dB`;
    popup.classList.remove("hidden");
    popup.innerHTML = `<button class="map-info-close" title="닫기">×</button><strong>격자 링크 상세</strong><br>
      <span>${mgrs}</span>
      <div class="loss-breakdown">
        <span>거리 기준여유</span><strong>${number(properties.distance_loss_db)}</strong>
        <span>평지 기준회절 보정</span><strong>+${number(properties.reference_diffraction_db)}</strong>
        <span>DEM 지형회절</span><strong>−${number(properties.terrain_diffraction_db)}</strong>
        <span>DSM 클러터 보정</span><strong>−${number(properties.clutter_loss_db)}</strong>
        <span>장비 여유</span><strong>${signedDb(properties.system_margin_db ?? 0, 2)}</strong>
        <span>최종 링크여유</span><strong>${number(properties.margin_db)}</strong>
      </div>`;
    popup.querySelector("button").addEventListener("click", () => popup.classList.add("hidden"));
  }

  function normalizeMargin(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return 0;
    const clamped = Math.round(Math.min(60, Math.max(-60, number)) * 10) / 10;
    return Object.is(clamped, -0) ? 0 : clamped;
  }

  function signedDb(value, digits = 1) {
    const number = Number(value) || 0;
    return `${number > 0 ? "+" : number < 0 ? "−" : ""}${Math.abs(number).toFixed(digits)} dB`;
  }

  function renderSettings() {
    const value = state.systemMarginDb.toFixed(1);
    $("#system-margin").value = value;
    $("#system-margin-range").value = value;
    const used = state.result ? Number(state.result.system_margin_db ?? 0) : null;
    const stale = used !== null && Math.abs(used - state.systemMarginDb) > 1e-9;
    $("#settings-status").className = `info-card${stale ? " warning" : ""}`;
    $("#settings-status").innerHTML = stale
      ? `현재 장비 여유 <strong>${signedDb(state.systemMarginDb)}</strong><br>표시 중인 결과는 ${signedDb(used)} 기준입니다. 다시 분석하면 반영됩니다.`
      : `현재 장비 여유 <strong>${signedDb(state.systemMarginDb)}</strong>${used !== null ? " · 표시 중인 결과에 적용됨" : ""}`;
  }

  function setSystemMargin(value) {
    state.systemMarginDb = normalizeMargin(value);
    saveAutosave();
    renderSettings();
  }

  let menuRelayId = null;
  function hideRelayMenu() { $("#relay-menu").classList.add("hidden"); }
  function showRelayMenu(relay, position) {
    menuRelayId = relay.id;
    const menu = $("#relay-menu");
    menu.classList.remove("hidden");
    const width = menu.offsetWidth || 150;
    const height = menu.offsetHeight || 40;
    menu.style.left = `${Math.min(position.x, window.innerWidth - width - 6)}px`;
    menu.style.top = `${Math.min(position.y, window.innerHeight - height - 6)}px`;
  }

  function openRelayMoveDialog(relayId) {
    const relay = selectedPlan()?.relays.find((value) => value.id === relayId);
    if (!relay) return;
    $("#relay-move-dialog").dataset.relayId = relay.id;
    $("#relay-move-title").textContent = `${relay.id} 중계소 위치이동`;
    $("#relay-move-current").textContent = relay.mgrs;
    $("#relay-move-mgrs").value = "";
    $("#relay-move-error").classList.add("hidden");
    $("#relay-move-dialog").classList.remove("hidden");
    $("#relay-move-mgrs").focus();
  }

  function closeRelayMoveDialog() { $("#relay-move-dialog").classList.add("hidden"); }

  async function submitRelayMove(event) {
    event.preventDefault();
    const relayId = $("#relay-move-dialog").dataset.relayId;
    const relay = selectedPlan()?.relays.find((value) => value.id === relayId);
    if (!relay) { closeRelayMoveDialog(); return; }
    try {
      const point = await api("/api/mgrs", {mgrs: $("#relay-move-mgrs").value});
      closeRelayMoveDialog();
      window.RelayMap.zoomTo([point.lon, point.lat]);
      await moveRelayAndReanalyze(relay, {lng: point.lon, lat: point.lat});
    } catch (error) {
      $("#relay-move-error").textContent = error.message;
      $("#relay-move-error").classList.remove("hidden");
    }
  }

  function projectPayload() {
    return {schema_version: 2, command: state.command, command_antenna: state.commandAntenna, units: state.units, relay_antennas: state.relayAntennas, system_margin_db: state.systemMarginDb, system_margin_basis: MARGIN_BASIS};
  }

  function saveAutosave() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(projectPayload())); } catch (_) { /* ignore */ }
  }

  function restorePayload(payload) {
    if (!payload || ![1, 2].includes(payload.schema_version)) throw new Error("지원하지 않는 프로젝트 파일입니다.");
    state.command = payload.command || null;
    state.commandAntenna = payload.command_antenna === "short" ? "short" : "long";
    state.units = payload.schema_version === 2 && Array.isArray(payload.units)
      ? payload.units.slice(0, 5).map((unit, index) => ({id: `U${index + 1}`, name: String(unit.name || `${index + 1}부대`).slice(0, 30), route: Array.isArray(unit.route) ? unit.route.slice(0, 30) : []}))
      : [{id: "U1", name: "1부대", route: Array.isArray(payload.route) ? payload.route.slice(0, 30) : []}];
    if (!state.units.length) state.units = [{id: "U1", name: "1부대", route: []}];
    state.activeUnitId = state.units[0].id;
    state.relayAntennas = Array.isArray(payload.relay_antennas) ? payload.relay_antennas.slice(0, 20) : ["long", "long", "long"];
    if (!state.relayAntennas.length) state.relayAntennas = ["long"];
    state.editPoint = null;
    let marginNotice = "";
    if (payload.system_margin_basis === MARGIN_BASIS) {
      state.systemMarginDb = normalizeMargin(payload.system_margin_db ?? DEFAULT_SYSTEM_MARGIN_DB);
    } else {
      const previous = normalizeMargin(payload.system_margin_db ?? 0);
      state.systemMarginDb = DEFAULT_SYSTEM_MARGIN_DB;
      if (Math.abs(previous - DEFAULT_SYSTEM_MARGIN_DB) > 1e-9) {
        marginNotice = `장비 여유를 보정값 ${signedDb(DEFAULT_SYSTEM_MARGIN_DB)}(1차 실측·지형 보간·위치 보정)로 맞췄습니다 (이전 ${signedDb(previous)}).`;
      }
    }
    renderSettings();
    $("#command-antenna").value = state.commandAntenna;
    $("#command-mgrs").value = state.command ? state.command.mgrs : "";
    invalidateResult();
    refresh();
    if (!state.command && state.units.every((unit) => unit.route.length === 0)) {
      $("#analysis-status").textContent = "분석 대기";
      $("#analysis-status").className = "status-chip";
    }
    window.RelayMap.fitInputs();
    // Returned, not shown here: the caller combines it with its own message.
    return marginNotice;
  }

  function download(name, content, type) {
    const url = URL.createObjectURL(new Blob([content], {type}));
    const anchor = document.createElement("a");
    anchor.href = url; anchor.download = name; anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function exportCsv() {
    const plan = selectedPlan();
    if (!plan) return;
    const rows = [["구분", "ID", "MGRS_시작", "MGRS_종료", "안테나", "거리_m", "연결률_pct", "원인", "도로가장자리거리_m", "도로구분", "도로종류"]];
    plan.relays.forEach((relay) => {
      const road = relay.road || {};
      rows.push(["중계소", relay.id, relay.mgrs, "", relay.antenna, "", plan.connected_percent, "", road.edge_distance_m ?? "", road.class_name ?? "", road.kind_name ?? ""]);
    });
    plan.gaps.forEach((gap) => rows.push(["음영구간", gap.id, gap.start_mgrs, gap.end_mgrs, "", gap.distance_m, plan.connected_percent, gap.cause, "", "", ""]));
    download("relay-analysis.csv", "\ufeff" + rows.map((row) => row.map((cell) => `"${String(cell).replaceAll('"', '""')}"`).join(",")).join("\r\n"), "text/csv;charset=utf-8");
  }

  function bindEvents() {
    $$(".tab").forEach((tab) => tab.addEventListener("click", () => switchTab(tab.dataset.tab)));
    $("#pick-command").addEventListener("click", () => setMode("command"));
    $("#mode-command").addEventListener("click", () => setMode("command"));
    $("#start-route").addEventListener("click", () => setMode("route"));
    $("#mode-route").addEventListener("click", () => setMode("route"));
    $("#finish-route").addEventListener("click", () => setMode("none"));
    const undo = () => { if (activeRoute().length) { activeRoute().pop(); invalidateResult(); refresh(); } };
    $("#undo-route").addEventListener("click", undo);
    $("#undo-route-panel").addEventListener("click", undo);
    $("#clear-route").addEventListener("click", () => { activeUnit().route = []; invalidateResult(); refresh(); });
    $("#unit-list").addEventListener("click", (event) => {
      const button = event.target.closest("[data-unit-id]");
      if (!button) return;
      state.activeUnitId = button.dataset.unitId; state.editPoint = null; setMode("none"); refresh();
    });
    $("#add-unit").addEventListener("click", () => {
      if (state.units.length >= 5) return;
      const id = `U${state.units.length + 1}`;
      state.units.push({id, name: `${state.units.length + 1}부대`, route: []});
      state.activeUnitId = id; invalidateResult(); refresh();
    });
    $("#remove-unit").addEventListener("click", () => {
      if (state.units.length <= 1) return;
      const index = state.units.findIndex((unit) => unit.id === state.activeUnitId);
      state.units.splice(index, 1);
      state.units.forEach((unit, unitIndex) => { unit.id = `U${unitIndex + 1}`; if (/^\d+부대$/.test(unit.name)) unit.name = `${unitIndex + 1}부대`; });
      state.activeUnitId = state.units[Math.max(0, index - 1)].id; invalidateResult(); refresh();
    });
    $("#zoom-in").addEventListener("click", () => window.RelayMap.zoomIn());
    $("#zoom-out").addEventListener("click", () => window.RelayMap.zoomOut());
    $("#fit-map").addEventListener("click", () => window.RelayMap.fitInputs());
    $("#route-list").addEventListener("click", (event) => {
      const button = event.target.closest("[data-delete-point]");
      if (button) {
        state.editPoint = null;
        activeRoute().splice(Number(button.dataset.deletePoint), 1); invalidateResult(); refresh();
        return;
      }
      if (event.target.closest("[data-cancel-edit]")) return cancelPointEdit();
      const row = event.target.closest("[data-edit-point]");
      if (row) startPointEdit(Number(row.dataset.editPoint));
    });
    $("#route-list").addEventListener("submit", (event) => {
      const form = event.target.closest("[data-edit-form]");
      if (!form) return;
      event.preventDefault();
      submitPointEdit(Number(form.dataset.editForm));
    });
    $("#route-list").addEventListener("input", (event) => {
      if (event.target.id !== "point-edit-input" || !state.editPoint) return;
      state.editPoint.draft = event.target.value;
      if (state.editPoint.error) {
        state.editPoint.error = "";
        const note = $(".point-edit-note");
        if (note) { note.classList.remove("error"); note.textContent = "Enter 적용 · Esc 취소"; }
      }
    });
    $("#relay-count").addEventListener("input", (event) => {
      const count = Number(event.target.value);
      while (state.relayAntennas.length < count) state.relayAntennas.push("long");
      state.relayAntennas = state.relayAntennas.slice(0, count);
      invalidateResult(); refresh();
    });
    $("#relay-list").addEventListener("change", (event) => {
      const select = event.target.closest("[data-relay-index]");
      if (!select) return;
      state.relayAntennas[Number(select.dataset.relayIndex)] = select.value; invalidateResult(); refresh();
    });
    $("#command-antenna").addEventListener("change", (event) => { state.commandAntenna = event.target.value; invalidateResult(); });
    $("#apply-command-mgrs").addEventListener("click", async () => {
      try {
        const point = await api("/api/mgrs", {mgrs: $("#command-mgrs").value});
        await setCommandFromMap(point);
        window.RelayMap.zoomTo([point.lon, point.lat]);
      } catch (error) { toast(error.message, true); }
    });
    $("#run-analysis").addEventListener("click", runAnalysis);
    $("#system-margin").addEventListener("change", (event) => setSystemMargin(event.target.value));
    $("#system-margin").addEventListener("keydown", (event) => { if (event.key === "Enter") setSystemMargin(event.target.value); });
    $("#apply-settings").addEventListener("click", () => setSystemMargin($("#system-margin").value));
    $("#system-margin-range").addEventListener("input", (event) => setSystemMargin(event.target.value));
    $("#reset-margin").addEventListener("click", () => setSystemMargin(DEFAULT_SYSTEM_MARGIN_DB));
    $("#settings-rerun").addEventListener("click", () => {
      setSystemMargin($("#system-margin").value);
      switchTab("results");
      runAnalysis();
    });
    $("#relay-menu").addEventListener("click", (event) => {
      const button = event.target.closest("[data-relay-action]");
      if (!button) return;
      hideRelayMenu();
      if (button.dataset.relayAction === "move") openRelayMoveDialog(menuRelayId);
    });
    document.addEventListener("click", (event) => { if (!event.target.closest("#relay-menu")) hideRelayMenu(); });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      hideRelayMenu();
      closeRelayMoveDialog();
      cancelPointEdit();
    });
    $("#relay-move-form").addEventListener("submit", submitRelayMove);
    $("#relay-move-cancel").addEventListener("click", closeRelayMoveDialog);
    $("#relay-move-dialog").addEventListener("click", (event) => { if (event.target.id === "relay-move-dialog") closeRelayMoveDialog(); });
    $("#plan-cards").addEventListener("click", (event) => {
      const card = event.target.closest("[data-plan-id]");
      if (!card) return;
      state.selectedPlanId = card.dataset.planId; renderResults();
    });
    $("#result-relays").addEventListener("click", (event) => {
      const item = event.target.closest("[data-relay-id]");
      const relay = selectedPlan().relays.find((value) => value.id === item?.dataset.relayId);
      if (relay) window.RelayMap.zoomTo([relay.lon, relay.lat]);
    });
    $("#gap-list").addEventListener("click", (event) => {
      const item = event.target.closest("[data-gap-id]");
      const gap = selectedPlan().gaps.find((value) => value.id === item?.dataset.gapId);
      if (!gap) return;
      const feature = selectedPlan().route_geojson.features[gap.start_index];
      if (feature) window.RelayMap.zoomTo(feature.geometry.coordinates[0]);
    });
    $("#relocation-content").addEventListener("click", (event) => {
      const item = event.target.closest("[data-relocation-phase]");
      const value = state.result?.relocation.find((entry) => entry.phase === Number(item?.dataset.relocationPhase));
      if (value) window.RelayMap.zoomTo(value.to);
    });
    $("#new-project").addEventListener("click", () => {
      state.command = null;
      state.units = [{id: "U1", name: "1부대", route: []}];
      state.activeUnitId = "U1";
      state.relayAntennas = ["long", "long", "long"];
      state.commandAntenna = "long";
      state.systemMarginDb = DEFAULT_SYSTEM_MARGIN_DB;
      state.editPoint = null;
      renderSettings();
      $("#command-mgrs").value = "";
      invalidateResult();
      refresh();
      $("#analysis-status").textContent = "분석 대기";
      $("#analysis-status").className = "status-chip";
    });
    $("#save-project").addEventListener("click", () => download("relay-project.json", JSON.stringify(projectPayload(), null, 2), "application/json"));
    $("#load-project").addEventListener("change", async (event) => {
      try {
        const notice = restorePayload(JSON.parse(await event.target.files[0].text()));
        toast(notice ? `프로젝트를 불러왔습니다. ${notice}` : "프로젝트를 불러왔습니다.", false, notice ? 7000 : 3200);
      } catch (error) { toast(error.message, true); }
      event.target.value = "";
    });
    $("#export-csv").addEventListener("click", exportCsv);
    $("#export-map").addEventListener("click", () => { const a = document.createElement("a"); a.href = window.RelayMap.exportPng(); a.download = "relay-map.png"; a.click(); });
  }

  async function initialize() {
    bindEvents();
    try {
      const status = await api("/api/status");
      await window.RelayMap.initialize({
        onCommandPick: (lngLat) => setCommandFromMap(lngLat),
        onCommandDrag: (lngLat) => setCommandFromMap(lngLat, true),
        onCommandClick: (command) => showRelayCoverage({...command, id: "CP", antenna: state.commandAntenna}),
        onRoutePick: addRoutePoint,
        onRouteDrag: dragRoutePoint,
        onRelayClick: showRelayCoverage,
        onRelayDrag: moveRelayAndReanalyze,
        onRelayContextMenu: showRelayMenu,
        onRelocationClick: (item) => toast(`${item.relay_id} → ${item.to_mgrs}`),
        onResultSegment: (properties) => toast(properties.cause === "terrain_nodata" ? "지형자료 없음 구간" : "통신 음영 추정 구간", true),
        onCoverageCell: showCoverageCell,
        onCursorMove: updateCursorMgrs,
      });
      $("#data-status").textContent = `${status.terrain.crs} · ${status.terrain.resolution_m[0]}m 준비`;
      $("#data-status").className = "status-chip ready";
      $("#footer-data").textContent = `DEM/DSM ${status.terrain.resolution_m[0]}m · 휴리스틱 DSM`;
      const autosave = localStorage.getItem(STORAGE_KEY);
      if (autosave) {
        try {
          const notice = restorePayload(JSON.parse(autosave));
          if (notice) toast(`자동저장을 불러왔습니다. ${notice}`, false, 7000);
        } catch (_) { refresh(); }
      } else refresh();
    } catch (error) {
      $("#data-status").textContent = "데이터 오류";
      $("#data-status").className = "status-chip error";
      toast(error.message, true);
    }
  }

  initialize();
}());
