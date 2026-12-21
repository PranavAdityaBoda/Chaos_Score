// Handles every API failure: a time limit on the request, an error message, and a retry.
async function load() {
  const items = document.getElementById("items");
  try {
    const response = await fetch("/api/items", { signal: AbortSignal.timeout(3000) });
    if (!response.ok) throw new Error(`status ${response.status}`);
    const data = await response.json();
    if (!Array.isArray(data)) throw new Error("unexpected answer");
    items.textContent = data.map((item) => item.name).join(", ");
  } catch {
    items.textContent = "Items are unavailable right now. Retrying...";
    setTimeout(load, 2000);
  }
}
load();
