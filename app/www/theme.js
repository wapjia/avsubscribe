(() => {
  const storageKey = "avsubscribe.theme";
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
  let preference = "system";

  try {
    const savedPreference = window.localStorage.getItem(storageKey);
    if (savedPreference === "light" || savedPreference === "dark") preference = savedPreference;
  } catch {
    // Embedded browsers can deny storage access.
  }

  function applyTheme() {
    document.documentElement.dataset.theme = preference === "system"
      ? (systemTheme.matches ? "dark" : "light")
      : preference;
  }

  applyTheme();
  systemTheme.addEventListener("change", applyTheme);

  document.addEventListener("DOMContentLoaded", () => {
    const menu = document.querySelector("#brand-menu");
    const control = document.querySelector("#appearance-theme");
    control.value = preference;
    control.addEventListener("change", () => {
      preference = control.value;
      applyTheme();
      try {
        window.localStorage.setItem(storageKey, preference);
      } catch {
        // The selected theme still applies for the current page.
      }
    });

    document.addEventListener("pointerdown", (event) => {
      if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
    menu.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !menu.open) return;
      menu.open = false;
      menu.querySelector("summary").focus();
    });
  });
})();
