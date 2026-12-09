"""Repository-local agent configuration recorded by Git object identity."""

CONFIG_FILES = (
    ".mcp.json",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/launch.json",
    ".codex/config.toml",
    ".codex/hooks.json",
)
CONFIG_TREES = (
    ".claude/agents",
    ".claude/commands",
    ".claude/hooks",
    ".claude/skills",
    ".claude/output-styles",
    ".agents/skills",
    ".codex/agents",
    ".codex/rules",
    ".codex/skills",
)


INSTRUCTION_NAMES = {"AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md"}


def is_agent_config(path):
    # Git paths use "/" on all platforms. Match repository scopes at any depth.
    scoped = "/" + path + "/"
    return any(scoped.endswith("/" + name + "/") for name in CONFIG_FILES) or any(
        "/" + tree + "/" in scoped for tree in CONFIG_TREES
    )


def metadata_only(path):
    name = path.rsplit("/", 1)[-1]
    if name in INSTRUCTION_NAMES or name == "REVIEW.md":
        return False
    return is_agent_config(path)
