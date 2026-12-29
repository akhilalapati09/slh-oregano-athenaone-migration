"""The sync agent's version: one semantic number MAJOR.MINOR.PATCH, shown in the start log, the tray tooltip and ping, and
used as the release version (versions/<v> folder, S3 release folder). Bump rule: feature addition -> MAJOR, minor
enhancement -> MINOR, bug fix -> PATCH. Written only by `agent_release_tool build --bump {feature,enhancement,fix}`
(history in CHANGELOG.md next to this file). No imports: the launcher reads it even when the agent's packages are broken."""

AGENT_VERSION = "3.10.1"
