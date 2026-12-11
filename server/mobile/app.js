(() => {
  "use strict";
  const key = "medicalradar.mobile.access";
  const $ = (id) => document.getElementById(id);
  const number = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 1 });
  let token = "";
  let beds = [];
  let rows = [];
  let snapshot = false;
  let state = "idle";
  let prior = new Map();

  // The desktop code can include a SHA-256 fingerprint after the token.
  // A web page cannot pin a certificate itself. TLS trust is handled by the browser.
  try { token = localStorage.getItem(key) || ""; } catch { /* storage may be blocked */ }
  function acceptPairing() {
    if (!location.hash) return;
    const code = new URLSearchParams(location.hash.slice(1)).get("code");
    history.replaceState(null, "", location.pathname);
    const match = /^([A-Za-z0-9_-]{1,128})(?:\.[a-f0-9]{64})?$/i.exec(code ?? "");
    if (match) {
      token = match[1];
      try { localStorage.setItem(key, token); } catch { /* works in memory too */ }
    } else if (code !== null) {
      token = "";
      try { localStorage.removeItem(key); } catch { /* storage may be blocked */ }
    }
  }
  acceptPairing();
  window.addEventListener("hashchange", acceptPairing);

  function hub(next, label, title = "", detail = "") {
    state = next;
    $("hub-pill").dataset.state = next;
    if ($("hub-state").textContent !== label) $("hub-state").textContent = label;
    $("notice").hidden = !title;
    if ($("notice-title").textContent !== title) $("notice-title").textContent = title;
    if ($("notice-detail").textContent !== detail) $("notice-detail").textContent = detail;
  }

  function reading(card, selector, value, unavailable) {
    const el = card.querySelector(selector);
    const measured = Number.isFinite(value) && value > 0;
    el.textContent = measured ? number.format(value) : (unavailable || "측정 중");
    el.dataset.empty = String(!measured);
    el.nextElementSibling.hidden = !measured;
  }

  function paint() {
    const byDevice = new Map(rows.map((row) => [row.serial, row]));
    const activeBeds = beds.filter((bed) => bed.active);
    const cards = activeBeds.map((bed) => {
      const serial = bed.installation?.serial;
      const row = byDevice.get(serial);
      const paired = row?.label === bed.label ? row : null;
      const online = state === "live" && bed.online && paired?.online === true;
      const live = online && Boolean(paired.ts);
      const last = serial ? prior.get(bed.label)?.get(serial) : null;
      return { bed, row: live ? paired : null, online, last };
    });
    cards.sort((a, b) => Number(Boolean(b.row?.fall)) - Number(Boolean(a.row?.fall)));
    const alerts = cards.filter(({ row }) => row?.fall).length;
    $("bed-count").textContent = snapshot ? ` · ${cards.length}` : "";
    const badge = $("alerts");
    badge.dataset.active = String(alerts > 0);
    const count = state === "live" && cards.length ? `낙상 의심 ${alerts}건` : "";
    if (badge.textContent !== count) badge.textContent = count;
    const fragment = document.createDocumentFragment();

    for (const { bed, row, online, last } of cards) {
      const card = $("bed-template").content.firstElementChild.cloneNode(true);
      const hasFall = row?.fall === true;
      card.dataset.fall = String(hasFall);
      card.querySelector("h3").textContent = `${bed.room}호 · ${bed.bedNo}번 침대`;
      card.querySelector(".ward").textContent = bed.ward || (bed.floor == null ? "병실" : `${bed.floor}층`);
      const presence = card.querySelector(".presence");
      const present = row?.presence === "재실";
      const absent = row?.presence === "공실" || row?.presence === "부재";
      presence.dataset.state = present ? "present" : absent || !online ? "neutral" : "waiting";
      presence.textContent = present ? "재실" : absent ? "부재" : online ? "측정 대기" : "확인 불가";
      const missing = !online ? "수신 없음" : absent ? "측정 안 함" : "";
      reading(card, ".heart", absent ? null : row?.heart, missing);
      reading(card, ".breath", absent ? null : row?.breath, missing);
      card.querySelector(".fall span").textContent = hasFall ? "낙상 의심" : row ? "낙상 알림 없음" :
        last?.fall ? "마지막 수신 · 낙상 의심" : "낙상 상태 미확인";
      if (!row && last?.fall) card.dataset.fall = "true";
      const updated = card.querySelector(".updated");
      const at = row?.ts || last?.ts;
      if (at) {
        updated.dateTime = at.replace(" ", "T");
        updated.textContent = `갱신 ${at.split(" ")[1] || at}`;
        updated.title = at;
      } else {
        updated.textContent = "갱신 —";
      }
      const reception = card.querySelector(".reception");
      reception.dataset.live = String(Boolean(online));
      reception.querySelector("span").textContent = online ? "수신 중" : "수신 끊김";
      fragment.append(card);
    }

    $("beds").replaceChildren(fragment);
    $("empty").hidden = cards.length > 0;
    $("empty").textContent = snapshot ? "표시할 활성 병상이 없습니다." :
      state === "live" || state === "idle" ? "병상 정보를 불러오는 중입니다." : "병상 정보를 표시할 수 없습니다.";
  }

  async function poll() {
    const start = performance.now();
    const requestToken = token;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 4000);
    try {
      const get = async (path) => {
        const headers = requestToken ? { Authorization: `Bearer ${requestToken}` } : {};
        const response = await fetch(path, {
          headers, cache: "no-store", credentials: "omit", redirect: "error", signal: controller.signal,
        });
        if (!response.ok) throw { status: response.status };
        const data = await response.json();
        if (!Array.isArray(data)) throw new Error("invalid response");
        return data;
      };
      const result = await Promise.all([get("/api/beds"), get("/api/live")]);
      if (requestToken !== token) return;
      [beds, rows] = result;
      snapshot = true;
      const nextPrior = new Map();
      const devices = new Map(rows.map((row) => [row.serial, row]));
      for (const bed of beds) {
        const serial = bed.installation?.serial;
        const row = devices.get(serial);
        const last = row?.label === bed.label && row.ts ? row : prior.get(bed.label)?.get(serial);
        if (last) nextPrior.set(bed.label, new Map([[serial, last]]));
      }
      prior = nextPrior;
      hub("live", "허브 연결됨");
    } catch (error) {
      if (requestToken !== token) return;
      if (error.status === 401) {
        token = "";
        try { localStorage.removeItem(key); } catch { /* storage may be blocked */ }
        hub("lost", "연결 필요", "접속 코드가 필요합니다", "허브의 연결 QR을 다시 스캔해 주세요.");
        beds = []; rows = []; prior.clear(); snapshot = false;
      } else if (error.status === 403) {
        hub("lost", "접속 제한", "이 기기에서는 허브에 접속할 수 없습니다",
          "허브의 HTTPS 주소와 네트워크 허용 목록을 확인해 주세요.");
        beds = []; rows = []; prior.clear(); snapshot = false;
      } else {
        hub("lost", "연결 끊김", "허브에 연결할 수 없습니다", snapshot ?
          "새 측정값을 받을 수 없습니다. 네트워크를 확인해 주세요." : "네트워크와 허브 전원을 확인해 주세요.");
      }
    } finally {
      clearTimeout(timeout);
      controller.abort();
      paint();
      setTimeout(poll, Math.max(350, 1500 - (performance.now() - start)));
    }
  }
  poll();
})();
