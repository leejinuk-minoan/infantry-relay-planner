"use strict";

(function installRelayMap() {
  const EMPTY = {type: "FeatureCollection", features: []};
  const KOREA_BOUNDS = [[124.3, 32.3], [132.4, 38.8]];
  let map;
  let mode = "none";
  let command = null;
  let units = [];
  let activeUnitId = "U1";
  let commandMarker = null;
  let routeMarkers = [];
  let relayMarkers = [];
  let relocationMarkers = [];
  let handlers = {};

  function baseStyle() {
    const archiveUrl = `${window.location.origin}/basemap/south-korea.pmtiles`;
    return {
      version: 8,
      sources: {
        basemap: {
          type: "vector",
          url: `pmtiles://${archiveUrl}`,
          attribution: "© OpenStreetMap contributors, ODbL",
        },
      },
      layers: [
        {id: "background", type: "background", paint: {"background-color": "#e9eee7"}},
        {id: "land", type: "fill", source: "basemap", "source-layer": "land", paint: {"fill-color": ["match", ["get", "kind"], "forest", "#d8e5d3", "wood", "#d8e5d3", "park", "#e2eadc", "farmland", "#eef0dd", "#f2f3ee"]}},
        {id: "sites", type: "fill", source: "basemap", "source-layer": "sites", minzoom: 10, paint: {"fill-color": "#e7e4de", "fill-opacity": 0.75}},
        {id: "ocean", type: "fill", source: "basemap", "source-layer": "ocean", paint: {"fill-color": "#c6dce7"}},
        {id: "water", type: "fill", source: "basemap", "source-layer": "water_polygons", paint: {"fill-color": "#b5d3e1"}},
        {id: "water-lines", type: "line", source: "basemap", "source-layer": "water_lines", paint: {"line-color": "#92c1d6", "line-width": ["interpolate", ["linear"], ["zoom"], 6, 0.5, 14, 2]}},
        {id: "boundaries", type: "line", source: "basemap", "source-layer": "boundaries", paint: {"line-color": "#75838b", "line-width": 1, "line-dasharray": [3, 2]}},
        {id: "streets", type: "line", source: "basemap", "source-layer": "streets", paint: {"line-color": "#aaa9a3", "line-width": ["interpolate", ["linear"], ["zoom"], 6, 0.4, 14, 2.4]}},
        {id: "labels", type: "symbol", source: "basemap", "source-layer": "place_labels", layout: {"text-field": ["coalesce", ["get", "name"], ["get", "name_en"]], "text-size": ["interpolate", ["linear"], ["zoom"], 5, 10, 12, 14], "text-allow-overlap": false}, paint: {"text-color": "#43515a", "text-halo-color": "#f7f9f4", "text-halo-width": 1.2}},
      ],
    };
  }

  function addOperationalLayers() {
    map.addSource("extended-search", {type: "geojson", data: EMPTY});
    map.addSource("relay-coverage", {type: "geojson", data: EMPTY});
    map.addSource("route-input", {type: "geojson", data: EMPTY});
    map.addSource("route-result", {type: "geojson", data: EMPTY});
    map.addSource("network-links", {type: "geojson", data: EMPTY});
    map.addSource("relocation", {type: "geojson", data: EMPTY});
    map.addLayer({id: "extended-search-fill", type: "fill", source: "extended-search", filter: ["==", ["get", "kind"], "ring"], paint: {"fill-color": "#7b8790", "fill-opacity": 0.16}});
    map.addLayer({id: "extended-search-hatch", type: "line", source: "extended-search", filter: ["==", ["get", "kind"], "hatch"], paint: {"line-color": "rgba(76,88,96,.55)", "line-width": 1, "line-dasharray": [3, 3]}});
    map.addLayer({id: "relay-coverage-fill", type: "fill", source: "relay-coverage", paint: {"fill-color": ["match", ["get", "status"], "very_good", "#2ca02c", "good", "#ffdd57", "caution", "#ff7f0e", "disconnected", "#d62728", "#808080"], "fill-opacity": 0.55}});
    map.addLayer({id: "relay-coverage-grid", type: "line", source: "relay-coverage", paint: {"line-color": "rgba(54,65,72,.6)", "line-width": 0.5}});
    map.addLayer({id: "route-input-halo", type: "line", source: "route-input", paint: {"line-color": "#ffffff", "line-width": 6}});
    map.addLayer({id: "route-input-line", type: "line", source: "route-input", paint: {"line-color": ["get", "unit_color"], "line-width": 3}});
    map.addLayer({id: "network-links-line", type: "line", source: "network-links", paint: {"line-color": ["case", ["get", "extended_los"], "#8c3cc2", [">=", ["get", "margin_db"], 0], "#2568c5", "#d94848"], "line-width": ["case", ["get", "extended_los"], 3, 2], "line-dasharray": [4, 2]}});
    map.addLayer({id: "route-disconnected-halo", type: "line", source: "route-result", filter: ["==", ["get", "status"], "disconnected"], paint: {"line-color": "rgba(217,72,72,.25)", "line-width": 14}});
    map.addLayer({id: "route-result-line", type: "line", source: "route-result", paint: {"line-color": ["match", ["get", "status"], "connected", "#15935f", "nodata", "#7b8790", "#d94848"], "line-width": ["match", ["get", "status"], "connected", 5, 7]}});
    map.addLayer({id: "relocation-lines", type: "line", source: "relocation", filter: ["==", ["get", "kind"], "move"], paint: {"line-color": "#8c3cc2", "line-width": 3, "line-dasharray": [2, 2]}});
    map.on("click", "route-result-line", (event) => {
      const feature = event.features && event.features[0];
      if (feature && feature.properties.status !== "connected" && handlers.onResultSegment) {
        handlers.onResultSegment(feature.properties);
      }
    });
    map.on("click", "relay-coverage-fill", (event) => {
      const feature = event.features && event.features[0];
      if (feature && handlers.onCoverageCell) handlers.onCoverageCell(feature.properties, event.lngLat);
    });
  }

  async function initialize(callbacks) {
    handlers = callbacks || {};
    window.maplibregl.setWorkerUrl("/vendor/maplibre-gl-csp-worker.js");
    const protocol = new window.pmtiles.Protocol();
    window.maplibregl.addProtocol("pmtiles", protocol.tile);
    const archive = new window.pmtiles.PMTiles(`${window.location.origin}/basemap/south-korea.pmtiles`);
    protocol.add(archive);
    await archive.getHeader();
    map = new window.maplibregl.Map({
      container: "map",
      style: baseStyle(),
      center: [127.7, 36.2],
      zoom: 6,
      minZoom: 4,
      maxZoom: 17,
      attributionControl: false,
      dragRotate: false,
      pitchWithRotate: false,
      localIdeographFontFamily: '"Malgun Gothic", sans-serif',
      preserveDrawingBuffer: true,
    });
    map.addControl(new window.maplibregl.AttributionControl({compact: true}), "bottom-right");
    await new Promise((resolve, reject) => {
      map.once("load", resolve);
      map.once("error", reject);
    });
    addOperationalLayers();
    map.on("click", (event) => {
      if (mode === "command" && handlers.onCommandPick) handlers.onCommandPick(event.lngLat);
      if (mode === "route" && handlers.onRoutePick) handlers.onRoutePick(event.lngLat);
    });
    map.on("mousemove", (event) => {
      map.getCanvas().style.cursor = mode === "none" ? "" : "crosshair";
      if (handlers.onCursorMove) handlers.onCursorMove(event.lngLat);
    });
    map.fitBounds(KOREA_BOUNDS, {padding: 24, duration: 0});
  }

  function setMode(next) {
    mode = next;
    if (map) map.getCanvas().style.cursor = next === "none" ? "" : "crosshair";
  }

  function markerElement(className, text) {
    const element = document.createElement("div");
    element.className = className;
    if (className.split(" ").includes("relay-marker")) {
      const span = document.createElement("span");
      span.textContent = text;
      element.appendChild(span);
    } else {
      element.textContent = text;
    }
    return element;
  }

  function renderInputs(nextCommand, nextUnits, nextActiveUnitId) {
    command = nextCommand;
    units = nextUnits || [];
    activeUnitId = nextActiveUnitId || "U1";
    if (commandMarker) commandMarker.remove();
    commandMarker = null;
    for (const marker of routeMarkers) marker.remove();
    routeMarkers = [];
    if (command) {
      commandMarker = new window.maplibregl.Marker({element: markerElement("command-marker", "CP"), draggable: true})
        .setLngLat([command.lon, command.lat]).addTo(map);
      commandMarker.on("dragend", () => {
        const value = commandMarker.getLngLat();
        if (handlers.onCommandDrag) handlers.onCommandDrag(value);
      });
      commandMarker.getElement().addEventListener("click", (event) => {
        event.stopPropagation();
        if (mode === "none" && handlers.onCommandClick) handlers.onCommandClick(command);
      });
    }
    const palette = ["#1f6feb", "#8b5cf6", "#e07a1f", "#d13f73", "#15935f"];
    const features = [];
    units.forEach((unit, unitIndex) => {
      const color = palette[unitIndex];
      unit.route.forEach((point, index) => {
        const element = markerElement(`route-marker${unit.id === activeUnitId ? " active" : ""}`, `P${String(index + 1).padStart(2, "0")}`);
        element.style.background = color;
        const marker = new window.maplibregl.Marker({element, draggable: true})
          .setLngLat([point.lon, point.lat]).addTo(map);
        marker.on("dragend", () => {
          const value = marker.getLngLat();
          if (handlers.onRouteDrag) handlers.onRouteDrag(unit.id, index, value);
        });
        routeMarkers.push(marker);
      });
      const coordinates = unit.route.map((point) => [point.lon, point.lat]);
      if (coordinates.length >= 2) features.push({type: "Feature", properties: {unit_id: unit.id, unit_color: color}, geometry: {type: "LineString", coordinates}});
    });
    map.getSource("route-input").setData({type: "FeatureCollection", features});
  }

  function clearResults() {
    for (const marker of relayMarkers) marker.remove();
    for (const marker of relocationMarkers) marker.remove();
    relayMarkers = [];
    relocationMarkers = [];
    if (!map) return;
    map.getSource("route-result").setData(EMPTY);
    map.getSource("network-links").setData(EMPTY);
    map.getSource("relocation").setData(EMPTY);
    clearCoverage();
  }

  function showPlan(plan, commandPoint, relocation) {
    clearResults();
    map.getSource("route-result").setData(plan.route_geojson || EMPTY);
    const byId = Object.fromEntries(plan.relays.map((relay) => [relay.id, relay]));
    const linkFeatures = plan.links.map((link) => {
      const parent = link.parent || [commandPoint.lon, commandPoint.lat];
      return {type: "Feature", properties: {margin_db: link.margin_db, child_id: link.child_id, extended_los: Boolean(link.extended_los)}, geometry: {type: "LineString", coordinates: [parent, link.child]}};
    });
    map.getSource("network-links").setData({type: "FeatureCollection", features: linkFeatures});
    plan.relays.forEach((relay) => {
      const element = markerElement(`relay-marker${relay.network_connected === false ? " disconnected" : ""}`, relay.id);
      let wasDragged = false;
      const marker = new window.maplibregl.Marker({element, draggable: true})
        .setLngLat([relay.lon, relay.lat]).addTo(map);
      marker.on("dragstart", () => { wasDragged = true; });
      marker.on("dragend", () => {
        const value = marker.getLngLat();
        if (handlers.onRelayDrag) handlers.onRelayDrag(relay, value);
        setTimeout(() => { wasDragged = false; }, 250);
      });
      marker.getElement().addEventListener("click", () => {
        if (!wasDragged && handlers.onRelayClick) handlers.onRelayClick(relay);
      });
      marker.getElement().addEventListener("contextmenu", (event) => {
        event.preventDefault();
        event.stopPropagation();
        if (handlers.onRelayContextMenu) handlers.onRelayContextMenu(relay, {x: event.clientX, y: event.clientY});
      });
      relayMarkers.push(marker);
    });
    const relocationFeatures = [];
    (relocation || []).forEach((item) => {
      relocationFeatures.push({type: "Feature", properties: {kind: "move", phase: item.phase}, geometry: {type: "LineString", coordinates: [item.from, item.to]}});
      const marker = new window.maplibregl.Marker({element: markerElement("relocation-marker", `M${item.phase}`)})
        .setLngLat(item.to).addTo(map);
      marker.getElement().addEventListener("click", () => handlers.onRelocationClick && handlers.onRelocationClick(item));
      relocationMarkers.push(marker);
    });
    map.getSource("relocation").setData({type: "FeatureCollection", features: relocationFeatures});
  }

  function fitInputs() {
    const coords = [];
    if (command) coords.push([command.lon, command.lat]);
    units.forEach((unit) => coords.push(...unit.route.map((point) => [point.lon, point.lat])));
    if (!coords.length) return map.fitBounds(KOREA_BOUNDS, {padding: 24});
    const bounds = coords.slice(1).reduce((box, coord) => box.extend(coord), new window.maplibregl.LngLatBounds(coords[0], coords[0]));
    map.fitBounds(bounds, {padding: 70, maxZoom: 13});
  }

  function zoomTo(coordinates) {
    map.easeTo({center: coordinates, zoom: Math.max(map.getZoom(), 13)});
  }

  function exportPng() { return map.getCanvas().toDataURL("image/png"); }
  function zoomIn() { map.zoomIn(); }
  function zoomOut() { map.zoomOut(); }

  function showCoverage(geojson, extendedGeojson) {
    map.getSource("extended-search").setData(extendedGeojson || EMPTY);
    map.getSource("relay-coverage").setData(geojson || EMPTY);
  }
  function clearCoverage() {
    if (!map) return;
    if (map.getSource("relay-coverage")) map.getSource("relay-coverage").setData(EMPTY);
    if (map.getSource("extended-search")) map.getSource("extended-search").setData(EMPTY);
  }

  window.RelayMap = Object.freeze({initialize, setMode, renderInputs, clearResults, showPlan, showCoverage, clearCoverage, fitInputs, zoomTo, exportPng, zoomIn, zoomOut});
}());
