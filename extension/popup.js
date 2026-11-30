"use strict";

document.getElementById("open").addEventListener("click", async () => {
  try {
    await messenger.tabs.create({ url: messenger.runtime.getURL("app.html") });
    window.close();
  } catch (error) {
    document.body.insertAdjacentHTML(
      "beforeend",
      '<p class="error">Could not open the scanner tab. Open the add-on from the Add-ons Manager instead.</p>'
    );
  }
});
