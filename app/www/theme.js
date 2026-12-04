(() => {
  const storageKey = "avsubscribe.theme";
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
  let preference = "system";
  let control;

  try {
    const savedPreference = window.localStorage.getItem(storageKey);
    if (savedPreference === "light" || savedPreference === "dark") preference = savedPreference;
  } catch {
    // Embedded browsers can deny storage access.
  }

  function applyTheme() {
    const theme = preference === "system"
      ? (systemTheme.matches ? "dark" : "light")
      : preference;
    document.documentElement.dataset.theme = theme;
    if (control) {
      control.setAttribute("aria-pressed", String(theme === "dark"));
      control.title = theme === "dark" ? "切换到浅色模式" : "切换到深色模式";
    }
  }

  applyTheme();
  systemTheme.addEventListener("change", applyTheme);

  document.addEventListener("DOMContentLoaded", () => {
    control = document.querySelector("#theme-toggle");
    applyTheme();
    control.addEventListener("click", () => {
      preference = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      applyTheme();
      try {
        window.localStorage.setItem(storageKey, preference);
      } catch {
        // The selected theme still applies for the current page.
      }
    });
  });
})();
