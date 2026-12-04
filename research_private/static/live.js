// Live prices for elements marked data-live="SYMBOL" (Recommendations, Autopilot). Polls every 30 s while
// the tab is visible. data-entry / data-side / data-qty add the move since entry and the profit or loss.
(function () {
  var els = Array.prototype.slice.call(document.querySelectorAll("[data-live]"));
  if (!els.length) return;
  var syms = Array.from(new Set(els.map(function (e) { return e.getAttribute("data-live"); }))).slice(0, 60);
  var stamp = document.getElementById("live-at");
  function fmt(n) { return n.toLocaleString("en-IN", {maximumFractionDigits: 2, minimumFractionDigits: 2}); }
  function paint(prices) {
    els.forEach(function (e) {
      var p = prices[e.getAttribute("data-live")];
      if (p == null) return;
      var entry = parseFloat(e.getAttribute("data-entry") || "0");
      var short = e.getAttribute("data-side") === "SELL";
      var qty = parseFloat(e.getAttribute("data-qty") || "0");
      var txt = "₹" + fmt(p);
      var cls = "";
      if (entry > 0) {
        var move = (short ? entry - p : p - entry);
        txt += " (" + (move >= 0 ? "+" : "") + (move / entry * 100).toFixed(2) + "%";
        if (qty > 0) txt += ", ₹" + (move * qty >= 0 ? "+" : "") + fmt(move * qty);
        txt += ")";
        cls = move > 0 ? "pos" : move < 0 ? "neg" : "";
      }
      e.textContent = txt;
      e.className = cls;
    });
  }
  function tick() {
    if (document.hidden) return;
    fetch("/api/quotes?s=" + encodeURIComponent(syms.join(",")), {credentials: "same-origin"})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        paint(d.prices || {});
        if (stamp) stamp.textContent = d.error ? ("Live prices unavailable: " + d.error) : ("Prices as of " + d.at + " IST");
      })
      .catch(function () {});
  }
  tick();
  setInterval(tick, 30000);
  document.addEventListener("visibilitychange", tick);
})();
