"""Recognition Pattern lifecycle: parsing, matching, validation, proposals, health, and rollback."""

from finance_bot.patterns.health import (
    PatternHealthReport,
    PatternHealthWarning,
    generate_pattern_health_report,
)
from finance_bot.patterns.matcher import (
    AmbiguousEntryRecord,
    ClassifiedEntryRecord,
    MatchOutcome,
    PatternApplyResult,
    apply_patterns_to_ledger,
    match_entry,
)
from finance_bot.patterns.models import (
    PatternMatchSpec,
    RecognitionPattern,
    TextPredicate,
    load_pattern_file,
    load_patterns,
    parse_pattern_markdown,
    render_pattern_markdown,
)
from finance_bot.patterns.proposals import (
    PatternProposalPreview,
    commit_pattern_proposal,
    propose_pattern,
)
from finance_bot.patterns.rollback import (
    execute_rollback_pattern,
    find_pattern_file,
    preview_rollback_pattern,
)

__all__ = [
    "AmbiguousEntryRecord",
    "ClassifiedEntryRecord",
    "MatchOutcome",
    "PatternApplyResult",
    "PatternHealthReport",
    "PatternHealthWarning",
    "PatternMatchSpec",
    "PatternProposalPreview",
    "RecognitionPattern",
    "TextPredicate",
    "apply_patterns_to_ledger",
    "commit_pattern_proposal",
    "execute_rollback_pattern",
    "find_pattern_file",
    "generate_pattern_health_report",
    "load_pattern_file",
    "load_patterns",
    "match_entry",
    "parse_pattern_markdown",
    "preview_rollback_pattern",
    "propose_pattern",
    "render_pattern_markdown",
]
