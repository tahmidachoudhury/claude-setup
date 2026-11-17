# Changelog

## Local changes

Changes made on top of the upstream skill, newest first.

### Simplified Technical English

- Core rule 14 and Quick Checks for ASD-STE100 Simplified Technical English in flavoured mode: sentence caps (20 words per instruction, 25 per description), one instruction per sentence, no phrasal verbs, no semicolons, verb over noun form, simple tenses, noun clusters of three words at most, hedges kept at their original strength. Detail in `references/ste100.md`. Source: danyuchn/asd-ste100-skill (MIT), structural rules only, no ASD dictionary.
- `scripts/ste-lint.py`, the structural linter from that repo, as the last Quick Check.
- Rule 13 in `references/voice-pass-prompt.md` with the same structural rules for the Sonnet pass.
- Scoring dimension Parseability. Threshold is now 49/70.

### Sonnet voice pass

- A Sonnet voice pass for file prose and for MR descriptions, GitLab comments and chat messages over about three sentences, run by the hooks in `hooks/voice-*.py`. The rewrite goes to a sibling `NAME.voice.md`, is checked mechanically for unchanged numbers, paths, refs and code, adopted wholesale if clean or borrowed sentence by sentence if not, then deleted.
- `references/voice-profile.md`: a template describing how you write. bootstrap.sh seeds `~/.claude/voice-profile.md` from it, and the pass reads that copy first.
- `references/voice-pass-prompt.md`: the Sonnet rewrite brief. It cuts to half the length or less, adds and keeps no opinions or commentary, and ends with a `Dropped:` list; the fact check fails only on new or altered facts.
- Core rule 13 (British English) and Quick Checks for American spelling and length budgets (MR description ~80 words, chat message three sentences, docs section ~150 words, TL;DR two sentences).

### Patterns from blader/humanizer

- Structures: formatting by rule (bold-label bullets, decorative headings, curly quotes), inflated verbs ("serves as", "boasts"), -ing riders, borrowed authority, chat residue, wrong reader.
- Phrases: closers and send-offs, disclaimers, more jargon rows (pivotal, leverage, seamlessly, robust, single pane of glass, silver bullet).
- SKILL.md: core rules 9-11 and eleven new quick checks, including an explicit final fact check.

## 2026-01-13

### Added

**Phrases (references/phrases.md)**
- Throat-clearing: "Here's what I find interesting", "Here's the problem though"
- Performative emphasis: "creeps in", "I promise", "They exist, I promise"
- Telling instead of showing: "This is genuinely hard", "This is what leadership actually looks like"

**Structures (references/structures.md)**
- Binary contrasts: "Not X. But Y.", "It's not this. It's that.", "stops being X and starts being Y"
- Rhythm patterns: staccato fragmentation, dashes for dramatic pause, hedging as reassurance
- Word patterns: absolute words (always, never, everyone, etc.), AI-overused intensifiers (deeply, truly, fundamentally, inherently, simply, literally, inevitably)

## 2026-01-12

- Restructured skill following Claude Code best practices (PR #1)
- Split into SKILL.md and references/ folder

## 2025-01-12

- Initial release
