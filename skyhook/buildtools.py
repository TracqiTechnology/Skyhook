"""The names of the build tools ``skyhook affected`` runs. `playwright:live.config.ts` is
Playwright with that configuration. Apart from :mod:`skyhook.runners` so that the CLI can list
them in its help without loading the runners."""

TOOLS = ("gradle", "android", "node", "playwright", "mix", "python", "swift", "go")
