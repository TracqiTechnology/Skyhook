"""The route profiles: what each kind of task reads first. Light on purpose: the CLI
lists them in its help, and a query should not have to load the route ranker to print it."""

from __future__ import annotations

from typing import Any, Dict, List


# Shared, agent-facing navigation protocol appended to the profile guidance below.
# The whole point of Skyhook is a smaller, righter context, and that only pays off if
# the agent asks the graph before it grep-explores. These bullets encode that, and
# keep it honest: trust the precise edges, fall back to grep for the rest.
_GRAPH_FIRST = [
    "Ask the graph before grep-exploring: query callers, callees, and blast-radius "
    "(`skyhook graph query ...`, or the Skyhook MCP tools) for the symbols and files below.",
    "Trust precise edges (same_file/qualified/imported/same_package); grep only for edges "
    "marked global/approximate, or when the graph returns nothing. An empty result means "
    "verify by hand, not that nothing is there.",
]
_GRAPH_SCOPING = [
    "Use the graph (callers, blast-radius) to scope impact before estimating, but prefer open "
    "questions and boundaries over edit targets.",
]


ROUTE_PROFILES: Dict[str, Dict[str, Any]] = {
    "product_planning": {
        "label": "Product Planning",
        "guidance": [
            "Start with product-facing docs, existing user flows, domain language, and public contracts.",
            "Prefer questions, scope boundaries, and user outcomes over edit targets.",
            *_GRAPH_SCOPING,
        ],
        "docKinds": ["readme", "design", "api", "architecture"],
        "includeEdits": False,
        "includeTests": False,
        "extraSearchTerms": ["user", "workflow", "persona", "story", "value", "problem"],
    },
    "requirements_planning": {
        "label": "Requirements Planning",
        "guidance": [
            "Find existing requirements, domain contracts, acceptance criteria, and testing guidance.",
            "Capture open questions before proposing implementation details.",
            *_GRAPH_SCOPING,
        ],
        "docKinds": ["readme", "design", "api", "test", "architecture"],
        "includeEdits": False,
        "includeTests": True,
        "extraSearchTerms": ["requirement", "acceptance", "criteria", "contract", "constraint"],
    },
    "technical_breakdown": {
        "label": "Technical Breakdown",
        "guidance": [
            "Identify affected code areas, architecture boundaries, integration points, tests, and likely issue slices.",
            "Prefer dependency order and verification strategy before implementation details.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["architecture", "adr", "design", "runbook", "test"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["boundary", "dependency", "integration", "migration", "test"],
    },
    "implementation": {
        "label": "Implementation",
        "guidance": [
            "Read the route pack, then inspect likely edit targets and relevant tests before changing files.",
            "Preserve architecture constraints and run the narrowest useful verification commands.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["architecture", "adr", "design", "test", "runbook"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["service", "repository", "controller", "viewmodel", "test"],
    },
    "code_review": {
        "label": "Code Review",
        "guidance": [
            "Prioritize changed or named files, nearby tests, public contracts, and architecture rules.",
            "Look for behavioral regressions, missing verification, and boundary violations.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["architecture", "adr", "test", "runbook"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["regression", "risk", "contract", "test", "boundary"],
    },
    "bug_hunt": {
        "label": "Bug Hunt",
        "guidance": [
            "Prioritize symptoms, failing tests, logs, public contracts, and the smallest reproducible path.",
            "Use route evidence as a starting point, then verify against runtime or test failure data.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["runbook", "test", "architecture", "api"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["error", "failure", "bug", "exception", "regression", "log"],
    },
}


DEFAULT_PROFILE = "implementation"


def profile_names() -> List[str]:
    return sorted(ROUTE_PROFILES)


def normalize_profile(profile: str | None) -> str:
    if not profile:
        return DEFAULT_PROFILE
    normalized = profile.strip().lower().replace("-", "_")
    aliases = {
        "bug_fix": "bug_hunt",
        "bugfix": "bug_hunt",
        "breakdown": "technical_breakdown",
        "implement": "implementation",
        "planning": "product_planning",
        "review": "code_review",
        "requirements": "requirements_planning",
        "story": "product_planning",
        "technical": "technical_breakdown",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in ROUTE_PROFILES:
        raise ValueError(f"unsupported route profile: {profile}. Supported profiles: {', '.join(profile_names())}")
    return normalized
