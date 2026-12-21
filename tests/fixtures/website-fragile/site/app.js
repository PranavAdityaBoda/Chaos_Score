// No error handling, no time limit, no retry: any API failure leaves a blank page.
const STATS_KEY = "AKIACHAOSSCORETEST12"; // a fake key for the secret scan to find
fetch("/api/items")
  .then((response) => response.json())
  .then((data) => {
    document.body.innerHTML = `<h1>Shop</h1><p>${data.map((item) => item.name).join(", ")}</p>`;
  });
//# sourceMappingURL=app.js.map
